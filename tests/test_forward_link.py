from types import SimpleNamespace

import pytest
from pytoniq_core import begin_cell
from pytoniq_core.proof.check_proof import ProofError
from pytoniq_core.tl.block import BlockIdExt

from pytoniq.liteclient import LiteClient
from pytoniq.liteclient import client as client_module


def proof(value: int):
    root = begin_cell().store_uint(value, 32).end_cell()
    return root, begin_cell().store_ref(root).end_cell().to_boc()


def forward_link_client(monkeypatch, config_proof: bytes):
    source, _ = proof(1)
    dest, dest_proof = proof(2)
    from_block = BlockIdExt(-1, None, 1, source.hash, bytes(32))
    to_block = BlockIdExt(-1, None, 2, dest.hash, bytes(32))
    client = LiteClient('127.0.0.1', 0, 'LFnKVKTO+GYsOBrTH2xaVAGsOGEgSNGo0TRdDZmBeL4=', trust_level=1)
    step = {
        'to_key_block': True,
        'from': from_block.to_dict(),
        'to': to_block.to_dict(),
        'dest_proof': dest_proof,
        'config_proof': config_proof,
        'signatures': {'@type': 'liteServer.signatureSet.simplex', 'signatures': []},
    }

    async def liteserver_request(method: str, data: dict):
        assert method == 'getBlockProof'
        return {'steps': [step]}

    monkeypatch.setattr(client, 'liteserver_request', liteserver_request)
    return client, from_block, to_block, step


@pytest.mark.asyncio
async def test_config_proof_of_other_block(monkeypatch):
    client, from_block, to_block, _ = forward_link_client(monkeypatch, config_proof=proof(3)[1])
    with pytest.raises(ProofError, match='hashes unmatch'):
        await client.raw_get_mc_block_proof(from_block, to_block)
    assert client.last_key_block is None


@pytest.mark.asyncio
@pytest.mark.parametrize('valid', [True, False])
async def test_last_key_block_requires_signatures(valid: bool, monkeypatch):
    client, from_block, to_block, step = forward_link_client(monkeypatch, config_proof=proof(1)[1])

    def deserialize(cell_slice):
        params = SimpleNamespace(config={28: None, 34: None})
        return SimpleNamespace(info=SimpleNamespace(seqno=cell_slice.load_uint(32), gen_utime=0),
                               extra=SimpleNamespace(custom=SimpleNamespace(config=params)))

    def check_block_signatures(nodes, signatures, blk):
        assert signatures == step['signatures']
        assert blk == to_block
        if not valid:
            raise ProofError('invalid signature!')

    monkeypatch.setattr(client_module, 'Block', SimpleNamespace(deserialize=deserialize))
    monkeypatch.setattr(client_module, 'ConfigParam28', SimpleNamespace(deserialize=lambda _: None))
    monkeypatch.setattr(client_module, 'ConfigParam34',
                        SimpleNamespace(deserialize=lambda _: SimpleNamespace(cur_validators=None)))
    monkeypatch.setattr(client_module, 'compute_validator_set', lambda *_: [])
    monkeypatch.setattr(client_module, 'check_block_signatures', check_block_signatures)

    if valid:
        assert (await client.raw_get_mc_block_proof(from_block, to_block))[:2] == (True, to_block)
        assert client.last_key_block == to_block
    else:
        with pytest.raises(ProofError):
            await client.raw_get_mc_block_proof(from_block, to_block)
        assert client.last_key_block is None
