"""usage: python soak.py mainnet|testnet <trust_level> <minutes>"""
import asyncio, collections, logging, os, random, resource, sys, time
import requests
from pytoniq_core import Address
from pytoniq import LiteBalancer

NET, TRUST, MINUTES = sys.argv[1], int(sys.argv[2]), float(sys.argv[3])
URL = {'mainnet': 'https://ton.org/global-config.json', 'testnet': 'https://ton.org/testnet-global.config.json'}[NET]
CONFIG = requests.get(URL, timeout=20).json()
ELECTOR = Address((-1, b'\x33' * 32))
logging.basicConfig(level=logging.WARNING, filename='soak.log')
logging.getLogger('LiteClient').setLevel(logging.ERROR)
NEW = not hasattr(__import__('pytoniq').LiteClient, 'block_updater')


def sockets(b):
    ips = {f"{p.server.host}:{p.server.port}" for p in b._peers}
    n = 0
    for fd in os.listdir('/proc/self/fd'):
        try: n += os.readlink(f'/proc/self/fd/{fd}').startswith('socket:')
        except OSError: pass
    return n


def rss():
    with open('/proc/self/statm') as f: return int(f.read().split()[1]) * 4096 // 2 ** 20


def drop(peer, hole=False):
    if NEW:
        t = peer._connection and peer._connection._transport
    else:
        t = peer.writer and peer.writer.transport
    if t: t.abort()


async def main():
    b = LiteBalancer.from_config(CONFIG, TRUST, 10)
    t = time.time()
    await b.start_up()
    print(f'{NET} trust_level={TRUST} peers={b.peers_num} start_up {time.time() - t:.1f}s alive={b.alive_peers_num} archive={b.archival_peers_num}', flush=True)
    total, errors, lat = collections.Counter(), collections.Counter(), []

    async def one(name, coro):
        t = time.time()
        try:
            await asyncio.wait_for(coro, 120)
            total['ok'] += 1
        except Exception as e:
            total['failed'] += 1
            errors[f'{name}: {type(e).__name__}: {str(e)[:90]}'] += 1
        lat.append(time.time() - t)

    async def get_block():
        blk = b.last_mc_block
        if blk is None: raise Exception('no last block')
        await b.raw_get_block_header(blk)

    end = time.time() + MINUTES * 60
    minute = n = 0
    pending = set()
    next_report = time.time() + 60
    gap = max_gap = 0
    last, last_at, back = 0, time.time(), 0
    cpu = time.process_time()
    while time.time() < end:
        n += 1
        jobs = [('getTime', b.get_time())]
        if n % 2 == 0: jobs.append(('getAccountState', b.raw_get_account_state(ELECTOR)))
        if n % 5 == 0: jobs.append(('getBlockHeader', get_block()))
        if n % 30 == 0: jobs.append(('getTransactions', b.get_transactions(ELECTOR, 20)))
        if n % 60 == 0: jobs.append(('archive lookup', b.lookup_block(-1, -2 ** 63, random.randint(1, 1000), only_archive=True)))
        for j in jobs:
            t = asyncio.ensure_future(one(*j)); pending.add(t); t.add_done_callback(pending.discard)
        blk = b.last_mc_block
        seqno = blk.seqno if blk else 0
        if seqno > last: max_gap = max(max_gap, time.time() - last_at); last, last_at = seqno, time.time()
        elif seqno < last: back += 1
        await asyncio.sleep(0.5)
        if time.time() >= next_report:
            minute += 1; next_report += 60
            lat.sort()
            dropped = ''
            if minute % 5 == 0 and minute < MINUTES - 2:
                for p in b._peers: drop(p)
                dropped = ' | now dropping all connections'
            print(f'{minute:3d} min: ok={total["ok"]} failed={total["failed"]} alive={b.alive_peers_num} archive={b.archival_peers_num} block={last} max block gap={max_gap:.1f}s back={back} '
                  f'latency p50={lat[len(lat) // 2]:.2f} p99={lat[int(len(lat) * .99)]:.2f} max={lat[-1]:.1f} sockets={sockets(b)} tasks={len(asyncio.all_tasks())} rss={rss()}MB '
                  f'cpu={(time.process_time() - cpu) / 60 * 100:.0f}%{dropped}', flush=True)
            cpu = time.process_time(); lat.clear(); max_gap = 0
    await asyncio.wait(pending, timeout=60) if pending else None
    for k, v in errors.most_common(20): print(f'  {v:5d} {k}')
    await b.close_all()
    await asyncio.sleep(1)
    print('left after close_all: sockets', sockets(b), 'tasks', len(asyncio.all_tasks()) - 1)

asyncio.run(main())
