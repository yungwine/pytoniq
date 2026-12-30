import pytest
from nacl.signing import SigningKey
from pytoniq_core import Cell, HashMap, begin_cell
from pytoniq_core.boc import Builder
from pytoniq_core.boc.exotic import CellTypes
from pytoniq_core.proof.check_proof import ProofError, calculate_node_id_short, get_simplex_data_to_sign
from pytoniq_core.tl.block import BlockIdExt
from pytoniq_core.tl.generator import TlGenerator

from pytoniq.liteclient import LiteClient

SCHEMAS = TlGenerator.with_default_schemas().generate()
KEYS = [SigningKey(bytes([i]) * 32) for i in range(1, 5)]
EMPTY = begin_cell().end_cell()


def exotic(type_: int, *refs: Cell) -> Builder:
    builder = Builder(type_=type_).store_uint(type_, 8)
    for ref in refs:
        builder.store_ref(ref)
    return builder


def prune(cell: Cell) -> Cell:
    return (exotic(CellTypes.pruned_branch).store_uint(1, 8)
            .store_bytes(cell.get_hash(0)).store_uint(cell.get_depth(0), 16).end_cell())


def merkle_proof(cell: Cell) -> bytes:
    return (exotic(CellTypes.merkle_proof, cell)
            .store_bytes(cell.get_hash(0)).store_uint(cell.get_depth(0), 16).end_cell().to_boc())


def block_info(seqno: int, key_block: bool) -> Cell:
    return (begin_cell()
            .store_bytes(b'\x9b\xc7\xa9\x87')
            .store_uint(0, 32)  # version
            .store_uint(0, 6)  # not_master .. want_merge
            .store_bool(key_block)
            .store_uint(0, 1 + 8)  # vert_seqno_incr, flags
            .store_uint(seqno, 32)
            .store_uint(0, 32)  # vert_seq_no
            .store_uint(0, 2 + 6)  # shard_ident
            .store_int(-1, 32)
            .store_uint(0, 64)
            .store_uint(1700000000 + seqno, 32)  # gen_utime
            .store_uint(0, 64 * 2 + 32 * 4)  # start_lt .. prev_key_block_seqno
            .store_ref(prune(EMPTY))  # prev_ref
            .end_cell())


def validators_config() -> Cell:
    validators = HashMap(16, value_serializer=lambda key, dest: dest.store_bytes(b'\x53\x8e\x81\x27\x8a')
                         .store_bytes(bytes(key.verify_key)).store_uint(1, 64))
    for i, key in enumerate(KEYS):
        validators.set(i, key)
    config = HashMap(32, value_serializer=lambda src, dest: dest.store_ref(src))
    config.set(28, begin_cell().store_uint(0xc2, 8).store_uint(1, 8).store_uint(1, 32 * 4).end_cell())
    config.set(34, begin_cell().store_uint(0x12, 8).store_uint(0, 64).store_uint(len(KEYS), 16)
               .store_uint(len(KEYS), 16).store_uint(len(KEYS), 64).store_dict(validators.serialize()).end_cell())
    return config.serialize()


def block_extra(key_block: bool) -> Cell:
    custom = (begin_cell().store_bytes(b'\xcc\xa5').store_bool(key_block)
              .store_uint(0, 2)  # shard_hashes, shard_fees
              .store_ref(begin_cell().store_uint(0, 3).end_cell()))
    if key_block:
        custom.store_bytes(bytes(32)).store_ref(validators_config())
    return (begin_cell().store_bytes(b'\x4a\x33\xf6\xfd')
            .store_ref(prune(EMPTY)).store_ref(prune(EMPTY)).store_ref(prune(EMPTY))
            .store_bytes(bytes(64)).store_bit(1).store_ref(custom.end_cell()).end_cell())


def make_block(seqno: int, key_block: bool) -> tuple:
    root = (begin_cell().store_bytes(b'\x11\xef\x55\xaa').store_int(-3, 32)
            .store_ref(block_info(seqno, key_block)).store_ref(prune(EMPTY)).store_ref(prune(EMPTY))
            .store_ref(block_extra(key_block)).end_cell())
    return BlockIdExt(-1, None, seqno, root.get_hash(0), bytes([seqno]) * 32), merkle_proof(root)


def sign(message: bytes, keys: list) -> list:
    return [{'node_id_short': calculate_node_id_short(bytes(key.verify_key)).hex(),
             'signature': key.sign(message).signature} for key in keys]


def ordinary_set(blk: BlockIdExt, keys: list) -> dict:
    return {'@type': 'liteServer.signatureSet.ordinary', 'validator_set_hash': 0, 'catchain_seqno': 0,
            'signatures': sign(b'pn\x0b\xc5' + blk.root_hash + blk.file_hash, keys)}


def simplex_set(blk: BlockIdExt, keys: list) -> dict:
    result = {'@type': 'liteServer.signatureSet.simplex', 'cc_seqno': 0, 'validator_set_hash': 0,
              'session_id': '55' * 32, 'slot': 7,
              'candidate': SCHEMAS.serialize('consensus.candidateHashDataEmpty', {
                  'block': blk.to_dict(), 'parent': {'slot': 6, 'hash': '66' * 32}})}
    return result | {'signatures': sign(get_simplex_data_to_sign(result, blk), keys)}


SOURCE, SOURCE_PROOF = make_block(1, key_block=True)
KEY_BLOCK, KEY_BLOCK_PROOF = make_block(5, key_block=True)
REGULAR_BLOCK, REGULAR_BLOCK_PROOF = make_block(6, key_block=False)


async def prove(client: LiteClient, monkeypatch, to_block: BlockIdExt, dest_proof: bytes, to_key_block: bool,
                signatures: dict, config_proof: bytes = SOURCE_PROOF):
    response = SCHEMAS.serialize('liteServer.partialBlockProof', {
        'complete': True, 'from': SOURCE.to_dict(), 'to': to_block.to_dict(),
        'steps': [{'@type': 'liteServer.blockLinkForward', 'to_key_block': to_key_block, 'from': SOURCE.to_dict(),
                   'to': to_block.to_dict(), 'dest_proof': dest_proof, 'config_proof': config_proof,
                   'signatures': signatures}]})

    async def liteserver_request(method: str, data: dict):
        assert method == 'getBlockProof'
        return SCHEMAS.deserialize(response)[0]

    monkeypatch.setattr(client, 'liteserver_request', liteserver_request)
    return await client.raw_get_mc_block_proof(SOURCE, to_block, return_best_key_block=True)


@pytest.fixture
def client():
    return LiteClient('127.0.0.1', 0, 'LFnKVKTO+GYsOBrTH2xaVAGsOGEgSNGo0TRdDZmBeL4=', trust_level=0,
                      init_key_block=SOURCE)


@pytest.mark.asyncio
@pytest.mark.parametrize('make_signatures', [ordinary_set, simplex_set])
async def test_forward_link(client, monkeypatch, make_signatures):
    result = await prove(client, monkeypatch, REGULAR_BLOCK, REGULAR_BLOCK_PROOF, False,
                         make_signatures(REGULAR_BLOCK, KEYS[:3]))
    assert result[:3] == (True, REGULAR_BLOCK, SOURCE)
    assert client.last_key_block == SOURCE

    result = await prove(client, monkeypatch, KEY_BLOCK, KEY_BLOCK_PROOF, True, make_signatures(KEY_BLOCK, KEYS[:3]))
    assert result[:2] == (True, KEY_BLOCK)
    assert client.last_key_block == KEY_BLOCK


@pytest.mark.asyncio
@pytest.mark.parametrize('make_signatures', [ordinary_set, simplex_set])
async def test_not_enough_signatures(client, monkeypatch, make_signatures):
    with pytest.raises(ProofError, match='has not been signed'):
        await prove(client, monkeypatch, KEY_BLOCK, KEY_BLOCK_PROOF, True, make_signatures(KEY_BLOCK, KEYS[:2]))
    assert client.last_key_block is None


@pytest.mark.asyncio
async def test_config_proof_of_other_block(client, monkeypatch):
    with pytest.raises(ProofError, match='hashes unmatch'):
        await prove(client, monkeypatch, REGULAR_BLOCK, REGULAR_BLOCK_PROOF, False, simplex_set(REGULAR_BLOCK, KEYS),
                    config_proof=KEY_BLOCK_PROOF)
    assert client.last_key_block is None


@pytest.mark.asyncio
@pytest.mark.parametrize('make_signatures', [ordinary_set, simplex_set])
@pytest.mark.parametrize('block, block_proof, to_key_block', [
    (REGULAR_BLOCK, REGULAR_BLOCK_PROOF, True),
    (KEY_BLOCK, KEY_BLOCK_PROOF, False),
])
async def test_key_block_flag_mismatch(client, monkeypatch, make_signatures, block, block_proof, to_key_block):
    with pytest.raises(ProofError, match='key block flag mismatch'):
        await prove(client, monkeypatch, block, block_proof, to_key_block, make_signatures(block, KEYS))
    assert client.last_key_block is None


@pytest.mark.asyncio
@pytest.mark.parametrize('make_signatures', [ordinary_set, simplex_set])
async def test_seqno_mismatch(client, monkeypatch, make_signatures):
    block = BlockIdExt(-1, None, 1000, KEY_BLOCK.root_hash, KEY_BLOCK.file_hash)
    with pytest.raises(ProofError, match='seqno mismatch'):
        await prove(client, monkeypatch, block, KEY_BLOCK_PROOF, True, make_signatures(block, KEYS))
    assert client.last_key_block is None
