import asyncio
import base64
import hashlib

import pytest
import pytest_asyncio
from pytoniq_core.crypto.ciphers import Client, Server, aes_ctr_decrypt, aes_ctr_encrypt, create_aes_ctr_cipher, get_shared_key
from pytoniq_core.tl.block import BlockIdExt
from pytoniq_core.tl.generator import TlGenerator

from pytoniq.liteclient import BalancerError, LiteBalancer, LiteClient, LiteClientConnectionError

SCHEMAS = TlGenerator.with_default_schemas().generate()


def block(seqno: int) -> BlockIdExt:
    return BlockIdExt(-1, None, seqno, bytes(32), bytes(32))


class FakeLiteServer:
    """Answers every query with `now`"""

    def __init__(self, now: int):
        self.key = Client(Client.generate_ed25519_private_key())
        self.now = now
        self.drop_on_query = False
        self.silent = False
        self.writers = []
        self.queries = 0

    async def start(self) -> LiteClient:
        self.server = await asyncio.start_server(self.serve, '127.0.0.1', 0)
        port = self.server.sockets[0].getsockname()[1]
        return LiteClient('127.0.0.1', port, base64.b64encode(self.key.ed25519_public.encode()).decode(), timeout=3)

    def stop(self):
        self.server.close()
        for writer in self.writers:
            writer.transport.abort()

    async def serve(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter):
        self.writers.append(writer)
        handshake = await reader.readexactly(256)
        checksum = handshake[64:96]
        key = get_shared_key(self.key.x25519_private.encode(), Server('', 0, handshake[32:64]).x25519_public.encode())
        rand = aes_ctr_decrypt(create_aes_ctr_cipher(key[:16] + checksum[16:], checksum[:4] + key[20:]), handshake[96:])
        assert hashlib.sha256(rand).digest() == checksum
        encryptor = create_aes_ctr_cipher(rand[:32], rand[64:80])
        decryptor = create_aes_ctr_cipher(rand[32:64], rand[80:96])

        def send(data: bytes):
            writer.write(aes_ctr_encrypt(encryptor, LiteClient.serialize_packet(data)))

        send(b'')
        try:
            while True:
                length = int.from_bytes(aes_ctr_decrypt(decryptor, await reader.readexactly(4)), 'little')
                packet = aes_ctr_decrypt(decryptor, await reader.readexactly(length))
                query = SCHEMAS.deserialize(packet[32:-32])[0]
                if query['@type'] == 'tcp.ping':
                    send(SCHEMAS.serialize(SCHEMAS.get_by_name('tcp.pong'), {'random_id': query['random_id']}))
                    continue
                self.queries += 1
                if self.drop_on_query:
                    return self.stop()
                if self.silent:
                    continue
                answer = SCHEMAS.serialize(SCHEMAS.get_by_name('liteServer.currentTime'), {'now': self.now})
                send(SCHEMAS.serialize(SCHEMAS.get_by_name('adnl.message.answer'),
                                       {'query_id': bytes.fromhex(query['query_id'])[::-1], 'answer': answer}))
        except (asyncio.IncompleteReadError, ConnectionError):
            pass


@pytest.fixture
def servers():
    return [FakeLiteServer(now=1), FakeLiteServer(now=2)]


@pytest_asyncio.fixture
async def balancer(servers, monkeypatch):
    async def get_trusted_last_mc_block(self):
        return block(1)

    async def set_last_block(self, last_block):
        self.last_mc_block = last_block

    async def follow_blocks(self):
        self._set_healthy(True)
        await asyncio.sleep(100)

    async def check_archive(peer):
        return False

    monkeypatch.setattr(LiteClient, 'get_trusted_last_mc_block', get_trusted_last_mc_block)
    monkeypatch.setattr(LiteClient, '_set_last_block', set_last_block)
    monkeypatch.setattr(LiteClient, '_follow_blocks', follow_blocks)
    monkeypatch.setattr(LiteBalancer, 'check_archive', staticmethod(check_archive))
    balancer = LiteBalancer([await server.start() for server in servers], timeout=3)
    await balancer.start_up()
    balancer._peers[0].latency, balancer._peers[1].latency = 0.001, 1  # the first peer is preferred
    assert (await balancer.get_time())['now'] == 1
    yield balancer
    await balancer.close_all()
    for server in servers:
        server.stop()


def set_archives(balancer: LiteBalancer, *indexes: int):
    for i, stats in enumerate(balancer._stats):
        stats.archive = i in indexes


@pytest.mark.asyncio
async def test_connection_lost_during_request(balancer, servers):
    servers[0].drop_on_query = True
    results = await asyncio.wait_for(asyncio.gather(*[balancer.get_time() for _ in range(5)]), 2)
    assert [result['now'] for result in results] == [2] * 5


@pytest.mark.asyncio
async def test_connection_lost_before_request(balancer, servers):
    servers[0].stop()
    await asyncio.sleep(0.1)
    assert balancer.alive_peers_num == 1
    assert (await balancer.get_time())['now'] == 2
    assert balancer.alive_peers_num == 1


@pytest.mark.asyncio
async def test_archive_connection_lost(balancer, servers):
    set_archives(balancer, 0, 1)
    servers[0].stop()
    await asyncio.sleep(0.1)
    assert (await balancer.get_time(only_archive=True))['now'] == 2

    set_archives(balancer, 0)
    with pytest.raises(BalancerError):
        await balancer.get_time(only_archive=True)


@pytest.mark.asyncio
async def test_archive_timeout(balancer, servers):
    set_archives(balancer, 0)
    balancer.timeout = balancer._peers[0].timeout = 0.1
    servers[0].silent = True
    with pytest.raises(BalancerError):
        await asyncio.wait_for(balancer.get_time(only_archive=True), 1)


@pytest.mark.asyncio
async def test_lagging_peer(balancer):
    set_archives(balancer, 0)
    balancer._peers[1].last_mc_block = block(2)
    balancer._find_consensus_block = lambda: 2
    assert (await balancer.get_time(only_archive=True))['now'] == 1
    assert (await balancer.get_time())['now'] == 2
    for _ in range(10):
        assert (await balancer.get_time(choose_random=True))['now'] == 2

    balancer._peers[1].healthy = False
    assert (await balancer.get_time())['now'] == 1


@pytest.mark.asyncio
async def test_attempts_are_limited(balancer, monkeypatch):
    attempts = 0

    async def get_time(self):
        nonlocal attempts
        attempts += 1
        self.connections_num += 1  # the peer is reconnected before the next attempt
        raise LiteClientConnectionError

    monkeypatch.setattr(LiteClient, 'get_time', get_time)
    with pytest.raises(BalancerError):
        await asyncio.wait_for(balancer.get_time(), 1)
    assert attempts == 2


@pytest.mark.asyncio
async def test_no_retries_on_close(balancer, servers):
    servers[0].silent = True
    request = asyncio.create_task(balancer.get_time())
    await asyncio.sleep(0.1)
    await balancer.close_all()
    with pytest.raises(BalancerError):
        await asyncio.wait_for(request, 1)
    assert servers[1].queries == 0
