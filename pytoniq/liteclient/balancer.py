import asyncio
import logging
import random
import typing

import requests
from pytoniq_core import BlockIdExt, Block, Address, Account, ShardAccount, SimpleAccount, ShardDescr, Transaction, Cell
from pytoniq_core.proof.check_proof import ProofError
from pytoniq_core.tlb.block import BinTree

from .client import LiteClient
from .errors import LiteClientError, LiteClientConnectionError, LiteServerError, RunGetMethodError


class BalancerError(LiteClientError):
    pass


class _PeerStats:
    def __init__(self):
        self.requests = 0
        self.failures = 0
        self.ignore_until = 0.0
        self.archive: typing.Optional[bool] = None
        self.archive_checked_at = float('-inf')


class LiteBalancer:

    MAX_ANSWER_ERRORS = 3  # peers to ask before an error from a liteserver or a wrong answer is raised
    MIN_ATTEMPTS = 3
    MAX_IGNORE_TIME = 30
    ARCHIVE_CHECK_INTERVAL = 3600

    def __init__(self, peers: typing.List[LiteClient], timeout: int = 10):
        self._peers = peers
        self._stats = [_PeerStats() for _ in peers]
        self._checker: typing.Optional[asyncio.Task] = None
        self._state_changed: typing.Optional[asyncio.Event] = None
        self._background: typing.Set[asyncio.Task] = set()
        self._last_mc_block: typing.Optional[BlockIdExt] = None
        self._logger = logging.getLogger(self.__class__.__name__)

        self.inited = False
        self.max_req_per_peer = 100
        self.max_retries = 1
        self.timeout = timeout

    @property
    def peers_num(self):
        return len(self._peers)

    @property
    def _alive_peers(self) -> typing.Set[int]:
        return {i for i, peer in enumerate(self._peers) if peer.healthy}

    @property
    def _archival_peers(self) -> typing.Set[int]:
        return {i for i, stats in enumerate(self._stats) if stats.archive}

    @property
    def alive_peers_num(self):
        return len(self._alive_peers)

    @property
    def archival_peers_num(self):
        return len(self._archival_peers)

    @property
    def last_mc_block(self) -> typing.Optional[BlockIdExt]:
        """Last block known by most of the alive peers, never goes back"""
        seqno = self._find_consensus_block()
        if self._last_mc_block is None or seqno > self._last_mc_block.seqno:
            for i in self._alive_peers:
                if self._peers[i].last_mc_block.seqno == seqno:
                    self._last_mc_block = self._peers[i].last_mc_block
        return self._last_mc_block

    def set_max_retries(self, retries_num: int) -> None:
        self.max_retries = retries_num

    async def start_up(self):
        if self.inited:
            raise BalancerError('The balancer is already started')
        self.inited = True
        self._state_changed = asyncio.Event()
        sync_lock = asyncio.Lock()
        try:
            attempts = []
            for peer in self._peers:
                peer.wait_for_connection = False
                peer.on_state_change = self._on_state_change
                attempts.append(peer.start(sync_lock))
            await asyncio.wait(attempts, timeout=3)
            if not self._alive_peers:
                # the first sync with trust level 0 takes about a minute, the other peers use its result
                while not self._alive_peers and not all(attempt.done() for attempt in attempts):
                    await self._wait_for_changes(1)
                if not self._alive_peers:
                    await self._wait_for_changes(self.timeout)
                await asyncio.wait(attempts, timeout=3)
            await self._find_archives()
            self._checker = asyncio.create_task(self._check_archives())
        except BaseException:
            await self.close_all()
            raise
        if not self._alive_peers:
            self._logger.warning('no alive peers yet, still connecting')

    def _on_state_change(self, *_) -> None:
        self._state_changed.set()
        self._state_changed = asyncio.Event()

    async def _wait_for_changes(self, timeout: float) -> None:
        waiter = asyncio.ensure_future(self._state_changed.wait())
        try:
            await asyncio.wait({waiter}, timeout=timeout)
        finally:
            waiter.cancel()

    def _can_find_archive(self) -> bool:
        return not self._alive_peers or any(stats.archive or stats.archive is None and peer.healthy
                                            for stats, peer in zip(self._stats, self._peers))

    async def _find_archives(self):
        now = asyncio.get_running_loop().time()
        peers = [i for i in self._alive_peers
                 if self._stats[i].archive is None or now - self._stats[i].archive_checked_at > self.ARCHIVE_CHECK_INTERVAL]
        results = await asyncio.gather(*[self.check_archive(self._peers[i]) for i in peers], return_exceptions=True)
        for i, result in zip(peers, results):
            if isinstance(result, bool):
                if result != self._stats[i].archive:
                    self._stats[i].archive = result
                    self._on_state_change(self._peers[i])
                self._stats[i].archive_checked_at = now
            else:
                self._logger.info(f'Failed to check peer {i} on archival: {result}')

    async def _check_archives(self):
        while True:
            await asyncio.sleep(3)
            try:
                await self._find_archives()
            except Exception:
                self._logger.exception('failed to find archive peers')

    @staticmethod
    async def check_archive(peer: LiteClient) -> bool:
        block = {'workchain': -1, 'shard': -2 ** 63, 'seqno': random.randint(1, 1024)}  # as ton-http-api does
        try:
            await peer.liteserver_request('lookupBlock', {'mode': 1, 'id': block})
            return True
        except LiteServerError:
            return False

    async def connect(self):
        raise BalancerError('Use start_up()')

    def _find_consensus_block(self) -> int:
        seqnos = sorted((self._peers[i].last_mc_block.seqno for i in self._alive_peers), reverse=True)
        return seqnos[len(seqnos) * 2 // 3] if seqnos else 0  # block that knows at least 2/3 alive liteservers

    def _choose_peer(self, tried: typing.Dict[int, int], only_archive: bool, prefer_archive: bool,
                     choose_random: bool) -> typing.Optional[int]:
        """
        :param tried: {index: number of the connection that was used}, a peer can be tried again after reconnect
        """
        peers = [i for i in self._alive_peers
                 if tried.get(i) != self._peers[i].connections_num and (not only_archive or self._stats[i].archive)]
        if not peers:
            return None
        now = asyncio.get_running_loop().time()
        consensus = self._find_consensus_block()
        rules = [
            lambda i: self._stats[i].ignore_until <= now,
            lambda i: only_archive or self._peers[i].last_mc_block.seqno >= consensus,
            lambda i: self._stats[i].requests < self.max_req_per_peer,
        ]
        if prefer_archive:
            rules.append(lambda i: self._stats[i].archive)
        for rule in rules:
            peers = [i for i in peers if rule(i)] or peers
        if choose_random:
            return random.choice(peers)
        return min(peers, key=lambda i: (self._peers[i].latency or 0) * (1 + self._stats[i].requests))

    def _ignore_peer(self, ind: int) -> None:
        stats = self._stats[ind]
        stats.failures += 1
        stats.ignore_until = asyncio.get_running_loop().time() + min(2 ** stats.failures, self.MAX_IGNORE_TIME)

    async def _call_peer(self, ind: int, method_name: str, args: tuple, kwargs: dict):
        stats = self._stats[ind]
        stats.requests += 1
        try:
            result = await getattr(self._peers[ind], method_name)(*args, **kwargs)
            stats.failures = 0
            return result
        finally:
            stats.requests -= 1

    async def execute_method(self, method_name_: str, *args, **kwargs) -> typing.Union[dict, typing.Any]:
        only_archive = kwargs.pop('only_archive', False)
        choose_random = kwargs.pop('choose_random', False)
        if only_archive and choose_random:
            raise BalancerError('Currently you cant execute method for both random and archive peer')
        if not hasattr(LiteClient, method_name_):
            raise BalancerError('Unknown method for peer')

        loop = asyncio.get_running_loop()
        tried = {}
        errors = []  # answers of the peers, the first one is raised if nobody succeeds
        error = None
        wait_until = loop.time() + self.timeout
        for _ in range(max(self.max_retries * self.peers_num, self.MIN_ATTEMPTS)):
            ind = self._choose_peer(tried, only_archive, bool(errors), choose_random)
            while ind is None:
                if not self.inited:
                    raise BalancerError('The balancer is closed')
                if errors:
                    raise errors[0]
                if loop.time() >= wait_until or only_archive and not self._can_find_archive():
                    raise BalancerError(f'have no alive{" archive" if only_archive else ""} peers') from error
                await self._wait_for_changes(wait_until - loop.time())
                ind = self._choose_peer(tried, only_archive, False, choose_random)
            tried[ind] = self._peers[ind].connections_num
            try:
                return await self._call_peer(ind, method_name_, args, kwargs)
            except RunGetMethodError:
                raise
            except LiteClientConnectionError as e:
                error = e
            except asyncio.TimeoutError as e:
                error = e
                self._ignore_peer(ind)
            except LiteServerError as e:
                if e.is_wait_timeout and 'wait_masterchain_seqno' in method_name_:
                    raise
                error = e
                errors.append(e)
            except (LiteClientError, ProofError, AssertionError) as e:
                error = e
                errors.append(e)
                self._ignore_peer(ind)
            self._logger.debug(f'{method_name_} failed on peer {ind}: {type(error).__name__}: {error}')
            if len(errors) >= self.MAX_ANSWER_ERRORS:
                break
            wait_until = max(wait_until, loop.time() + self.timeout / 2)
        if errors:
            raise errors[0]
        raise BalancerError(f'request failed on all peers: {type(error).__name__}: {error}') from error

    @staticmethod
    def _get_args(locals_: dict):
        a = locals_.copy()
        for k in list(a.keys()):
            if k.startswith('_'):
                a.pop(k)
        a.pop('self')
        kwargs = a.pop('kwargs', {})
        a |= kwargs
        return a

    """CODE BELOW IS AUTOGENERATED. DO NOT EDIT MANUALLY"""

    async def get_masterchain_info(self, **kwargs):
        return await self.execute_method('get_masterchain_info', **self._get_args(locals())) 

    async def raw_wait_masterchain_seqno(self, seqno: int, timeout_ms: int, suffix: bytes = b'', **kwargs):
        return await self.execute_method('raw_wait_masterchain_seqno', **self._get_args(locals())) 

    async def wait_masterchain_seqno(self, seqno: int, timeout_ms: int, schema_name: str, data: dict = None, **kwargs):
        return await self.execute_method('wait_masterchain_seqno', **self._get_args(locals())) 

    async def get_masterchain_info_ext(self, **kwargs):
        return await self.execute_method('get_masterchain_info_ext', **self._get_args(locals())) 

    async def get_time(self, **kwargs):
        return await self.execute_method('get_time', **self._get_args(locals())) 

    async def get_version(self, **kwargs):
        return await self.execute_method('get_version', **self._get_args(locals())) 

    async def get_state(self, wc: int, shard: typing.Optional[int],
                        seqno: int, root_hash: typing.Union[str, bytes],
                        file_hash: typing.Union[str, bytes]
                        , **kwargs) -> dict:
        return await self.execute_method('get_state', **self._get_args(locals())) 

    async def raw_get_block_header(self, block: BlockIdExt, **kwargs) -> Block:
        return await self.execute_method('raw_get_block_header', **self._get_args(locals())) 

    async def get_block_header(self, wc: int, shard: typing.Optional[int], seqno: int,
                               root_hash: typing.Union[str, bytes],
                               file_hash: typing.Union[str, bytes]
                               , **kwargs) -> Block:
        return await self.execute_method('get_block_header', **self._get_args(locals())) 

    async def lookup_block(self, wc: int, shard: int, seqno: int = -1,
                           lt: typing.Optional[int] = None,
                           utime: typing.Optional[int] = None, **kwargs) -> typing.Tuple[BlockIdExt, Block]:
        return await self.execute_method('lookup_block', **self._get_args(locals())) 

    async def raw_get_block(self, block: BlockIdExt, **kwargs) -> Block:
        return await self.execute_method('raw_get_block', **self._get_args(locals())) 

    async def get_block(self, wc: int, shard: typing.Optional[int],
                        seqno: int, root_hash: typing.Union[str, bytes],
                        file_hash: typing.Union[str, bytes], **kwargs) -> Block:
        return await self.execute_method('get_block', **self._get_args(locals())) 

    async def raw_get_account_state(self, address: typing.Union[str, Address],
                                    block: typing.Optional[BlockIdExt] = None
                                    , **kwargs) -> typing.Tuple[typing.Optional[Account], typing.Optional[ShardAccount]]:
        return await self.execute_method('raw_get_account_state', **self._get_args(locals())) 

    async def get_account_state(self, address: typing.Union[str, Address], **kwargs) -> SimpleAccount:
        return await self.execute_method('get_account_state', **self._get_args(locals())) 

    async def run_get_method(self, address: typing.Union[Address, str],
                             method: typing.Union[int, str], stack: list,
                             block: BlockIdExt = None
                             , **kwargs) -> list:
        return await self.execute_method('run_get_method', **self._get_args(locals())) 

    async def run_get_method_remote(self, address: typing.Union[Address, str],
                                    method: typing.Union[int, str], stack: list,
                                    block: BlockIdExt = None
                                    , **kwargs) -> list:
        return await self.execute_method('run_get_method_remote', **self._get_args(locals())) 

    async def run_get_method_local(self, address: typing.Union[Address, str],
                                   method: typing.Union[int, str], stack: list,
                                   block: BlockIdExt = None, gas_limit: int = 300000, **kwargs) -> list:
        return await self.execute_method('run_get_method_local', **self._get_args(locals())) 

    async def raw_get_shard_info(self, block: typing.Optional[BlockIdExt] = None,
                                 wc: int = 0, shard: int = -9223372036854775808,
                                 exact: bool = True
                                 , **kwargs) -> ShardDescr:
        return await self.execute_method('raw_get_shard_info', **self._get_args(locals())) 

    async def raw_get_all_shards_info(self, block: typing.Optional[BlockIdExt] = None, **kwargs) -> typing.Dict[int, BinTree]:
        return await self.execute_method('raw_get_all_shards_info', **self._get_args(locals())) 

    async def get_all_shards_info(self, block: typing.Optional[BlockIdExt] = None, **kwargs) -> typing.List[BlockIdExt]:
        return await self.execute_method('get_all_shards_info', **self._get_args(locals())) 

    async def get_one_transaction(self, address: typing.Union[Address, str],
                                  lt: int, block: BlockIdExt
                                  , **kwargs) -> typing.Optional[Transaction]:
        return await self.execute_method('get_one_transaction', **self._get_args(locals())) 

    async def raw_get_transactions(self, address: typing.Union[Address, str], count: int,
                                   from_lt: int = None, from_hash: typing.Optional[bytes] = None
                                   , **kwargs) -> typing.Tuple[typing.List[Transaction], typing.List[BlockIdExt]]:
        return await self.execute_method('raw_get_transactions', **self._get_args(locals())) 

    async def get_transactions(self, address: typing.Union[Address, str], count: int,
                               from_lt: int = None, from_hash: typing.Optional[bytes] = None,
                               to_lt: int = 0
                               , **kwargs) -> typing.List[Transaction]:
        return await self.execute_method('get_transactions', **self._get_args(locals())) 

    async def raw_get_block_transactions(self, block: BlockIdExt, count: int = 1024, **kwargs) -> typing.List[dict]:
        return await self.execute_method('raw_get_block_transactions', **self._get_args(locals())) 

    async def raw_get_block_transactions_ext(self, block: BlockIdExt, count: int = 1024, **kwargs) -> typing.List[Transaction]:
        return await self.execute_method('raw_get_block_transactions_ext', **self._get_args(locals())) 

    async def raw_get_mc_block_proof(self, known_block: BlockIdExt, target_block: typing.Optional[BlockIdExt] = None,
                                     return_best_key_block=False
                                     , **kwargs) -> typing.Tuple[
                                                        bool,
                                                        BlockIdExt,
                                                        typing.Optional[BlockIdExt],
                                                        typing.Optional[int]
                                        ]:
        return await self.execute_method('raw_get_mc_block_proof', **self._get_args(locals())) 

    async def get_mc_block_proof(self, known_block: BlockIdExt,
                                 target_block: BlockIdExt,
                                 return_best_key_block=False
                                 , **kwargs) -> typing.Tuple[typing.Optional[BlockIdExt], int]:
        return await self.execute_method('get_mc_block_proof', **self._get_args(locals())) 

    async def prove_block(self, target_block: BlockIdExt, **kwargs) -> None:
        return await self.execute_method('prove_block', **self._get_args(locals())) 

    async def get_config_all(self, blk: typing.Optional[BlockIdExt] = None, **kwargs) -> dict:
        return await self.execute_method('get_config_all', **self._get_args(locals())) 

    async def get_config_params(self, params: typing.List[int], blk: typing.Optional[BlockIdExt] = None, **kwargs) -> dict:
        return await self.execute_method('get_config_params', **self._get_args(locals())) 

    async def get_libraries(self, library_list: typing.List[typing.Union[bytes, str]], **kwargs) -> typing.Dict[str, typing.Optional[Cell]]:
        return await self.execute_method('get_libraries', **self._get_args(locals())) 

    async def get_out_msg_queue_sizes(self, wc: int = None, shard: int = None, **kwargs):
        return await self.execute_method('get_out_msg_queue_sizes', **self._get_args(locals())) 

    async def nonfinal_get_validator_groups(self, wc: int = None, shard: int = None, **kwargs):
        return await self.execute_method('nonfinal_get_validator_groups', **self._get_args(locals())) 

    async def nonfinal_raw_get_candidate(self, candidate_id: dict, **kwargs):
        return await self.execute_method('nonfinal_raw_get_candidate', **self._get_args(locals())) 

    async def nonfinal_get_candidate(self, candidate_id: dict, **kwargs):
        return await self.execute_method('nonfinal_get_candidate', **self._get_args(locals())) 

    async def get_shard_block_proof(self, blk: BlockIdExt, prove_mc: bool = False, **kwargs):
        return await self.execute_method('get_shard_block_proof', **self._get_args(locals())) 

    """CODE ABOVE IS AUTOGENERATED. DO NOT EDIT MANUALLY"""

    async def raw_send_message(self, message: bytes, **kwargs):
        """Sends the message to 1/3 of alive peers, but not less than 4, and returns when one of them has accepted it"""
        only_archive = kwargs.pop('only_archive', False)
        if not self._alive_peers:
            await self._wait_for_changes(self.timeout)
        peers = [i for i in self._alive_peers if not only_archive or self._stats[i].archive]
        if not peers:
            raise BalancerError('have no alive peers')
        peers = random.sample(peers, min(len(peers), max(4, len(peers) // 3)))
        tasks = {asyncio.create_task(self._call_peer(i, 'raw_send_message', (message,), {})) for i in peers}
        self._background |= tasks  # the rest of the peers get the message in background
        for task in tasks:
            task.add_done_callback(self._on_message_sent)
        error = None
        while tasks:
            done, tasks = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
            for task in done:
                if task.cancelled():
                    error = BalancerError('The balancer is closed')
                elif task.exception() is not None:
                    error = task.exception()
                elif task.result() == 1:
                    return 1
                else:
                    error = BalancerError(f'message is not accepted, status {task.result()}')
        raise error

    def _on_message_sent(self, task: asyncio.Task) -> None:
        self._background.discard(task)
        if not task.cancelled():
            task.exception()  # mark as retrieved

    async def close_all(self):
        self.inited = False
        tasks = list(self._background)
        if self._checker is not None:
            tasks.append(self._checker)
            self._checker = None
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.wait(tasks)
        await asyncio.gather(*[peer.close() for peer in self._peers])
        if self._state_changed is not None:
            self._state_changed.set()

    async def close(self):
        raise BalancerError('Use .close_all()')

    @classmethod
    def from_config(cls, config: dict, trust_level: int = 2, timeout: int = 10):
        clients = []
        for i in range(len(config['liteservers'])):
            clients.append(LiteClient.from_config(config, i, trust_level, timeout))
        return cls(clients, timeout)

    @classmethod
    def from_mainnet_config(cls, trust_level: int = 0, timeout: int = 10):
        config = requests.get('https://ton.org/global-config.json').json()
        return cls.from_config(config, trust_level, timeout)

    @classmethod
    def from_testnet_config(cls, trust_level: int = 0, timeout: int = 10):
        config = requests.get('https://ton.org/testnet-global.config.json').json()
        return cls.from_config(config, trust_level, timeout)

    async def __aenter__(self):
        await self.start_up()
        return self

    async def __aexit__(self, exc_type, exc_val, exc_tb):
        await self.close_all()
        if exc_type:
            return False
        return True

