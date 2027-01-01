import asyncio
import hashlib
import logging
import typing

from pytoniq_core.crypto.ciphers import Server, Client, get_random, create_aes_ctr_cipher, aes_ctr_encrypt, aes_ctr_decrypt, get_shared_key
from pytoniq_core.tl.generator import TlGenerator

from .errors import LiteClientConnectionError

_schemas = TlGenerator.with_default_schemas().generate()
PING_ID = _schemas.get_by_name('tcp.ping').little_id()
ANSWER_ID = _schemas.get_by_name('adnl.message.answer').little_id()


def serialize_packet(data: bytes) -> bytes:
    payload = get_random(32) + data
    return (len(payload) + 32).to_bytes(4, 'little') + payload + hashlib.sha256(payload).digest()


def parse_tl_bytes(data: bytes) -> bytes:
    if data[0] < 254:
        return data[1:1 + data[0]]
    return data[4:4 + int.from_bytes(data[1:4], 'little')]


class LiteConnection(asyncio.Protocol):
    """
    One ADNL over TCP connection. It is opened once, closed once and never reused.
    """

    PING_INTERVAL = 5
    PONG_TIMEOUT = 10
    MAX_PACKET_SIZE = 1 << 24

    def __init__(self, server: Server, client: Client, on_close: typing.Callable[[], None]):
        self._loop = asyncio.get_running_loop()
        self._logger = logging.getLogger(self.__class__.__name__)
        self._transport: typing.Optional[asyncio.Transport] = None
        self._buffer = bytearray()
        self._queries: typing.Dict[bytes, asyncio.Future] = {}
        self._opened = self._loop.create_future()
        self._ping_timer: typing.Optional[asyncio.TimerHandle] = None
        self._ping_sent_at: typing.Optional[float] = None
        self._on_close = on_close
        self.close_reason: typing.Optional[Exception] = None

        rand = get_random(160)
        self._decryptor = create_aes_ctr_cipher(rand[0:32], rand[64:80])
        self._encryptor = create_aes_ctr_cipher(rand[32:64], rand[80:96])
        checksum = hashlib.sha256(rand).digest()
        key = get_shared_key(client.x25519_private.encode(), server.x25519_public.encode())
        cipher = create_aes_ctr_cipher(key[0:16] + checksum[16:32], checksum[0:4] + key[20:32])
        self._handshake = server.get_key_id() + client.ed25519_public.encode() + checksum + aes_ctr_encrypt(cipher, rand)

    @classmethod
    async def open(cls, server: Server, client: Client, timeout: float, on_close: typing.Callable[[], None]) -> 'LiteConnection':
        connection = cls(server, client, on_close)
        loop = connection._loop
        connecting = loop.create_task(loop.create_connection(lambda: connection, server.host, server.port))
        connecting.add_done_callback(connection._on_connected)
        timer = loop.call_later(timeout, connection.close, asyncio.TimeoutError('Liteserver did not answer the handshake'))
        try:
            await connection._opened
            return connection
        except BaseException:
            connecting.cancel()
            connection.close()
            raise
        finally:
            timer.cancel()

    @property
    def closed(self) -> bool:
        return self.close_reason is not None

    async def query(self, query: bytes, query_id: bytes, timeout: float) -> bytes:
        """
        :param query: serialized adnl.message.query
        :return: answer bytes
        """
        if self.closed:
            raise LiteClientConnectionError(f'Connection is closed: {self.close_reason}')
        future = self._loop.create_future()
        self._queries[query_id] = future
        timer = self._loop.call_later(timeout, self._fail, future, asyncio.TimeoutError())
        try:
            self._send(query)
            return await future
        finally:
            timer.cancel()
            self._queries.pop(query_id, None)

    def close(self, reason: typing.Optional[Exception] = None) -> None:
        if self.closed:
            return
        self.close_reason = reason or LiteClientConnectionError('closed by client')
        if self._ping_timer is not None:
            self._ping_timer.cancel()
        self._fail(self._opened, self.close_reason)
        for future in self._queries.values():
            self._fail(future, LiteClientConnectionError(f'Connection is closed: {self.close_reason}'))
        if self._transport is not None:
            self._transport.abort()
        self._on_close()

    def _on_connected(self, connecting: asyncio.Task) -> None:
        if not connecting.cancelled() and connecting.exception() is not None:
            self.close(LiteClientConnectionError(f'Failed to connect: {connecting.exception()}'))

    @staticmethod
    def _fail(future: asyncio.Future, error: Exception) -> None:
        if not future.done():
            future.set_exception(error)
            future.exception()  # mark as retrieved

    def _send(self, data: bytes) -> None:
        self._transport.write(aes_ctr_encrypt(self._encryptor, serialize_packet(data)))

    def _ping(self) -> None:
        now = self._loop.time()
        if self._ping_sent_at is None:
            self._ping_sent_at = now
        elif now - self._ping_sent_at >= self.PONG_TIMEOUT:
            return self.close(LiteClientConnectionError('liteserver stopped answering'))
        self._send(PING_ID + get_random(8))
        self._ping_timer = self._loop.call_later(self.PING_INTERVAL, self._ping)

    def connection_made(self, transport: asyncio.Transport) -> None:
        self._transport = transport
        if self.closed:
            return transport.abort()
        transport.write(self._handshake)

    def connection_lost(self, exc: typing.Optional[Exception]) -> None:
        self.close(LiteClientConnectionError(f'connection is lost: {exc}' if exc else 'closed by liteserver'))

    def data_received(self, data: bytes) -> None:
        self._ping_sent_at = None
        self._buffer += aes_ctr_decrypt(self._decryptor, data)
        while len(self._buffer) >= 4 and not self.closed:
            size = int.from_bytes(self._buffer[:4], 'little')
            if not 64 <= size <= self.MAX_PACKET_SIZE:
                return self.close(LiteClientConnectionError(f'wrong packet size {size}'))
            if len(self._buffer) < 4 + size:
                return
            packet = bytes(self._buffer[4:4 + size])
            del self._buffer[:4 + size]
            if hashlib.sha256(packet[:-32]).digest() != packet[-32:]:
                return self.close(LiteClientConnectionError('wrong packet checksum'))
            self._process_packet(packet[32:-32])

    def _process_packet(self, data: bytes) -> None:
        if not data:
            if not self._opened.done():
                self._opened.set_result(None)
                self._ping_timer = self._loop.call_later(self.PING_INTERVAL, self._ping)
        elif data[:4] == ANSWER_ID and len(data) > 36:
            future = self._queries.get(data[4:36])
            if future is not None and not future.done():
                future.set_result(parse_tl_bytes(data[36:]))
