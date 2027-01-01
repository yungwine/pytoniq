import asyncio
import base64
import hashlib

import pytest
import pytest_asyncio
from pytoniq_core.crypto.ciphers import Client, Server, aes_ctr_decrypt, aes_ctr_encrypt, create_aes_ctr_cipher, get_shared_key
from pytoniq_core.tl.generator import TlGenerator

from pytoniq.liteclient import BalancerError, LiteBalancer, LiteClient

SCHEMAS = TlGenerator.with_default_schemas().generate()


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
    async def update_last_blocks(self):
        pass

    async def block_updater(self):
        await asyncio.sleep(100)

    async def check_archive(peer):
        return False

    monkeypatch.setattr(LiteClient, 'update_last_blocks', update_last_blocks)
    monkeypatch.setattr(LiteClient, 'block_updater', block_updater)
    monkeypatch.setattr(LiteBalancer, 'check_archive', staticmethod(check_archive))
    balancer = LiteBalancer([await server.start() for server in servers], timeout=3)
    await balancer.start_up()
    balancer._av_resp_time = {0: 1, 1: 100}  # the first peer is preferred
    assert (await balancer.get_time())['now'] == 1
    yield balancer
    await balancer.close_all()
    for server in servers:
        server.stop()


@pytest.mark.asyncio
async def test_connection_lost_during_request(balancer, servers):
    servers[0].drop_on_query = True
    results = await asyncio.wait_for(asyncio.gather(*[balancer.get_time() for _ in range(5)]), 2)
    assert [result['now'] for result in results] == [2] * 5


@pytest.mark.asyncio
async def test_connection_lost_before_request(balancer, servers):
    servers[0].stop()
    await asyncio.sleep(0.1)
    assert balancer.alive_peers_num == 2
    assert (await balancer.get_time())['now'] == 2
    assert balancer.alive_peers_num == 1


@pytest.mark.asyncio
async def test_archive_connection_lost(balancer, servers):
    balancer._archival_peers = {0, 1}
    servers[0].stop()
    await asyncio.sleep(0.1)
    assert (await balancer.get_time(only_archive=True))['now'] == 2

    balancer._archival_peers = {0}
    with pytest.raises(BalancerError):
        await balancer.get_time(only_archive=True)


@pytest.mark.asyncio
async def test_archive_timeout(balancer, servers):
    balancer._archival_peers = {0}
    balancer._peers[0].timeout = 0.1
    servers[0].silent = True
    with pytest.raises(BalancerError):
        await asyncio.wait_for(balancer.get_time(only_archive=True), 1)


@pytest.mark.asyncio
async def test_lagging_peer(balancer):
    balancer._archival_peers = {0}
    balancer._mc_blocks = {0: 99, 1: 100, 2: 100, 3: 100}
    assert (await balancer.get_time(only_archive=True))['now'] == 1
    assert (await balancer.get_time())['now'] == 2
    for _ in range(10):
        assert (await balancer.get_time(choose_random=True))['now'] == 2

    balancer._alive_peers = {0}
    assert (await balancer.get_time())['now'] == 1


@pytest.mark.asyncio
async def test_attempts_are_limited(balancer, monkeypatch):
    attempts = 0

    async def get_time(self):
        nonlocal attempts
        attempts += 1
        balancer._alive_peers = {0, 1}  # peers are reconnected before the next attempt
        await asyncio.sleep(0)
        raise ConnectionResetError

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


@pytest.mark.asyncio
async def test_reconnect_after_all_connections_lost(balancer, servers, monkeypatch):
    async def block_updater(self):
        self.tasks['next block'] = self.loop.create_future()
        await self.tasks['next block']

    monkeypatch.setattr(LiteClient, 'block_updater', block_updater)
    for peer in balancer._peers:
        peer.updater.cancel()
        peer.updater = asyncio.create_task(peer.block_updater())

    # connections are lost while the checker waits for a ping answer from the first peer
    servers[0].silent = True
    queries = servers[0].queries
    while servers[0].queries == queries:
        await asyncio.sleep(0.01)
    for server in servers:
        for writer in server.writers:
            writer.transport.abort()
    servers[0].silent = False

    await asyncio.sleep(4)
    assert not balancer._checker.done()
    assert balancer.alive_peers_num == 2
    assert all(peer.inited for peer in balancer._peers)
