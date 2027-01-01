import asyncio

import pytest
from pytoniq_core import Address, Cell, HashMap, begin_cell
from pytoniq_core.boc import Builder
from pytoniq_core.boc.exotic import CellTypes
from pytoniq_core.proof.check_proof import ProofError
from pytoniq_core.tl.block import BlockIdExt

from pytoniq.liteclient import LiteClient
from pytoniq.liteclient.client import RunGetMethodError
from .test_forward_link import EMPTY, block_info, exotic, merkle_proof, prune

ADDRESS = Address((-1, b'\x33' * 32))
CODE = begin_cell().store_bytes(bytes.fromhex('ff0030f829')).end_cell()  # SETCP0 DROP CONFIGROOT
LIBRARY_CODE = exotic(CellTypes.library_ref).store_bytes(CODE.hash).end_cell()


def prune_refs(cell: Cell, *indexes: int) -> Cell:
    builder = Builder().store_bits(cell.bits)
    for i, ref in enumerate(cell.refs):
        builder.store_ref(prune(ref) if i in indexes else ref)
    return builder.end_cell()


def multi_root_boc(*roots: Cell) -> bytes:
    def depth(cell: Cell) -> int:
        return 1 + max(map(depth, cell.refs), default=0)

    cells = {}
    for root in roots:
        root.order(cells)
    indexes = {cell: i for i, cell in enumerate(sorted(cells, key=depth, reverse=True))}
    payload = b''.join(cell.serialize(indexes, 1) for cell in indexes)
    return (b'\xb5\xee\x9c\x72\x01\x02' + bytes([len(indexes), len(roots), 0]) + len(payload).to_bytes(2, 'big')
            + bytes(indexes[root] for root in roots) + payload)


def make_config(version: int) -> Cell:
    config = HashMap(32, value_serializer=lambda src, dest: dest.store_ref(src))
    config.set(0, begin_cell().store_bytes(b'\x55' * 32).end_cell())
    config.set(8, begin_cell().store_uint(0xc4, 8).store_uint(version, 32).store_uint(1, 64).end_cell())
    config.set(2 ** 32 - 1, EMPTY)  # param -1
    return config.serialize()


def make_account(code: Cell) -> Cell:
    return (begin_cell().store_bit(1).store_address(ADDRESS)
            .store_uint(0, 3 + 3 + 3).store_uint(1, 32).store_bit(0)  # storage_stat
            .store_uint(5, 64).store_coins(10 ** 9).store_bit(0)  # last_trans_lt, balance
            .store_bits('100110').store_ref(code).store_ref(EMPTY).end_cell())


def make_state(config: Cell, account: Cell) -> Cell:
    accounts = (begin_cell().store_bits('10').store_uint(256, 9).store_bytes(ADDRESS.hash_part)
                .store_uint(0, 5).store_coins(10 ** 9).store_bit(0)  # depth_balance
                .store_ref(account).store_bytes(bytes(32)).store_uint(5, 64).end_cell())
    accounts = (begin_cell().store_bit(1).store_ref(accounts)
                .store_uint(0, 5).store_coins(10 ** 9).store_bit(0).end_cell())
    totals = (begin_cell().store_uint(0, 64 * 2).store_coins(1).store_bit(0).store_coins(1).store_bit(0)
              .store_uint(0, 2).end_cell())
    mc_extra = (begin_cell().store_bytes(b'\xcc\x26').store_bit(1).store_ref(EMPTY)  # shard_hashes
                .store_bytes(b'\x55' * 32).store_ref(config)
                .store_ref(begin_cell().store_uint(0, 256).end_cell())
                .store_coins(1).store_bit(0).end_cell())
    return (begin_cell().store_bytes(b'\x90\x23\xaf\xe2').store_int(-239, 32)
            .store_uint(0, 2 + 6).store_int(-1, 32).store_uint(0, 64)  # shard_id
            .store_uint(100, 32).store_uint(0, 32).store_uint(1700000000, 32)  # seq_no, vert_seq_no, gen_utime
            .store_uint(5, 64).store_uint(1, 32).store_ref(EMPTY).store_bit(0)
            .store_ref(accounts).store_ref(totals).store_bit(1).store_ref(mc_extra).end_cell())


def make_block(state: Cell) -> Cell:
    old, new = prune(EMPTY), prune(state)
    update = (exotic(CellTypes.merkle_update, old, new)
              .store_bytes(old.get_hash(0)).store_bytes(new.get_hash(0))
              .store_uint(old.get_depth(0), 16).store_uint(new.get_depth(0), 16).end_cell())
    return (begin_cell().store_bytes(b'\x11\xef\x55\xaa').store_int(-239, 32)
            .store_ref(block_info(100, key_block=False)).store_ref(prune(EMPTY)).store_ref(update)
            .store_ref(prune(EMPTY)).end_cell())


def config_proof(state: Cell) -> bytes:
    return merkle_proof(Builder().store_bits(state.bits).store_ref(prune(state[0])).store_ref(prune(state[1]))
                        .store_ref(prune(state[2])).store_ref(prune_refs(state[3], 0)).end_cell())


CONFIG = make_config(9)


class FakeLiteServer:
    def __init__(self, code: Cell):
        self.requests = []
        self.libraries = [CODE]
        self.account = make_account(code)
        self.state = self.config_state = make_state(CONFIG, self.account)
        self.block = make_block(self.state)
        self.block_id = BlockIdExt(workchain=-1, shard=-2 ** 63, seqno=100, root_hash=self.block.get_hash(0),
                                   file_hash=bytes(32))

    async def request(self, method: str, data: dict) -> dict:
        self.requests.append(method)
        if method == 'getAccountState':
            # shard_proof is empty for masterchain accounts
            proof = multi_root_boc(Cell.one_from_boc(merkle_proof(self.block)),
                                   Cell.one_from_boc(merkle_proof(prune_refs(self.state, 0, 2, 3))))
            return {'shardblk': self.block_id.to_dict(), 'shard_proof': b'', 'proof': proof,
                    'state': self.account.to_boc()}
        if method == 'getLibraries':
            return {'result': [{'hash': lib.hash.hex(), 'data': lib.to_boc()} for lib in self.libraries]}
        assert method == 'getConfigAll'
        return {'state_proof': merkle_proof(self.block), 'config_proof': config_proof(self.config_state)}


@pytest.fixture
def server(request):
    return FakeLiteServer(getattr(request, 'param', CODE))


@pytest.fixture
def client(server, monkeypatch):
    client = LiteClient('127.0.0.1', 0, 'LFnKVKTO+GYsOBrTH2xaVAGsOGEgSNGo0TRdDZmBeL4=', trust_level=1)
    client.last_mc_block = server.block_id
    monkeypatch.setattr(client, 'liteserver_request', server.request)
    return client


@pytest.mark.asyncio
async def test_masterchain_account(client, server):
    result = await client.run_get_method_local(ADDRESS, 'config', [])
    assert result[0].hash == CONFIG.hash
    await client.run_get_method_local(ADDRESS, 'config', [])
    assert server.requests == ['getAccountState', 'getConfigAll', 'getAccountState']


@pytest.mark.asyncio
async def test_forged_config(client, server):
    server.config_state = make_state(make_config(1), server.account)
    with pytest.raises(ProofError):
        await client.run_get_method_local(ADDRESS, 'config', [])


@pytest.mark.asyncio
@pytest.mark.parametrize('server', [LIBRARY_CODE], indirect=True)
async def test_cached_library(client, server):
    for _ in range(2):
        result = await client.run_get_method_local(ADDRESS, 'config', [])
        assert result[0].hash == CONFIG.hash
    assert server.requests.count('getLibraries') == 1


@pytest.mark.asyncio
@pytest.mark.parametrize('server', [LIBRARY_CODE], indirect=True)
async def test_unknown_library(client, server):
    server.libraries = []
    with pytest.raises(RunGetMethodError):
        await client.run_get_method_local(ADDRESS, 'config', [])


@pytest.mark.asyncio
async def test_nonexistent_account(client, server, monkeypatch):
    async def request(method: str, data: dict):
        return await server.request(method, data) | {'state': b''}

    monkeypatch.setattr(client, 'liteserver_request', request)
    with pytest.raises(RunGetMethodError) as error:
        await client.run_get_method_local(ADDRESS, 'config', [])
    assert error.value.exit_code == -256


@pytest.fixture
def slow_client(client, server, monkeypatch):
    async def request(method: str, data: dict):
        result = await server.request(method, data)
        await asyncio.sleep(0.01)
        return result

    monkeypatch.setattr(client, 'liteserver_request', request)
    return client


@pytest.mark.asyncio
@pytest.mark.parametrize('server', [LIBRARY_CODE], indirect=True)
async def test_parallel_calls(slow_client, server):
    results = await asyncio.gather(*[slow_client.run_get_method_local(ADDRESS, 'config', []) for _ in range(100)])
    assert [result[0].hash for result in results] == [CONFIG.hash] * 100
    assert server.requests == ['getAccountState', 'getConfigAll', 'getLibraries']
    assert not slow_client._shared_requests

    await slow_client.run_get_method_local(ADDRESS, 'config', [])
    assert server.requests.count('getAccountState') == 2


@pytest.mark.asyncio
async def test_parallel_calls_on_different_blocks(slow_client, server):
    slow_client.trust_level = 2
    other_block = BlockIdExt(-1, None, 100, server.block_id.root_hash, b'\x01' * 32)
    await asyncio.gather(*[slow_client.run_get_method_local(ADDRESS, 'config', [], block)
                           for block in (server.block_id, other_block) for _ in range(5)])
    assert server.requests == ['getAccountState'] * 2 + ['getConfigAll']


@pytest.mark.asyncio
async def test_parallel_calls_error(slow_client, server):
    server.config_state = make_state(make_config(1), server.account)
    results = await asyncio.gather(*[slow_client.run_get_method_local(ADDRESS, 'config', []) for _ in range(5)],
                                   return_exceptions=True)
    assert [type(result) for result in results] == [ProofError] * 5

    server.config_state = server.state
    assert (await slow_client.run_get_method_local(ADDRESS, 'config', []))[0].hash == CONFIG.hash


@pytest.mark.asyncio
async def test_parallel_calls_cancel(slow_client, server):
    first, second = [asyncio.create_task(slow_client.run_get_method_local(ADDRESS, 'config', [])) for _ in range(2)]
    await asyncio.sleep(0.005)
    first.cancel()
    assert (await second)[0].hash == CONFIG.hash
    assert first.cancelled()
    assert server.requests.count('getAccountState') == 1
