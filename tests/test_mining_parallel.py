"""Tests de MiningService con PoW paralelo (pool real, N>1) y camino N=1."""

import asyncio
import logging
import multiprocessing
import os
from concurrent.futures import ProcessPoolExecutor
from concurrent.futures.process import BrokenProcessPool
from dataclasses import dataclass
from unittest.mock import AsyncMock, MagicMock

import pytest

from main.domain.models.block import Block
from main.domain.models.transaction import Transaction
from main.infrastructure.crypto.verifier import CryptographyVerifier
from main.infrastructure.genesis.seed_genesis_provider import SeedGenesisProvider
from main.infrastructure.mining import proof_of_work
from main.infrastructure.mining.proof_of_work import SHA256ProofOfWork
from main.infrastructure.serialization.canonical import coinbase_id
from main.infrastructure.validation.block_validator import DefaultBlockValidator
from main.infrastructure.validation.transaction_validator import DefaultTransactionValidator
from main.service.mining_service import MiningService
from tests import pow_parallel_doubles as doubles
from tests.node_test_helpers import wait_until
from tests.test_block_chain_validation import (
    DIFFICULTY,
    GENESIS_SEED,
    MINING_ADDRESS,
    MINING_REWARD,
    PREFUND_ACCOUNTS,
    PREFUND_AMOUNT,
    _mine_block,
)

WORKERS = 3
BOUND_SECONDS = 15


@dataclass
class PowEnv:
    pool: ProcessPoolExecutor
    stop_event: object
    started: object
    stopped: object
    pids: object


@pytest.fixture
def pow_env():
    ctx = multiprocessing.get_context()
    stop_event = ctx.Event()
    barrier = ctx.Barrier(WORKERS)
    pids = ctx.Array("i", WORKERS)
    started = ctx.Value("i", 0)
    stopped = ctx.Value("i", 0)
    pool = ProcessPoolExecutor(
        max_workers=WORKERS,
        mp_context=ctx,
        initializer=doubles.init_test_worker,
        initargs=(stop_event, barrier, pids, started, stopped),
    )
    yield PowEnv(pool, stop_event, started, stopped, pids)
    stop_event.set()
    pool.shutdown(wait=True, cancel_futures=True)


class FakeBlockchainRepository:
    def __init__(self, chain: list[Block]) -> None:
        self.chain = chain

    def get_last_block(self) -> Block | None:
        return self.chain[-1]

    def get_chain(self) -> list[Block]:
        return list(self.chain)

    def append_block(self, block: Block) -> bool:
        self.chain.append(block)
        return True


class FakeTransactionRepository:
    def __init__(self) -> None:
        self.mempool: list[Transaction] = []

    def get_mempool(self) -> list[Transaction]:
        return list(self.mempool)

    def remove_from_mempool(self, tx_ids: list[str]) -> None:
        self.mempool[:] = [tx for tx in self.mempool if tx.id not in tx_ids]


def _genesis() -> Block:
    return SeedGenesisProvider(
        GENESIS_SEED, PREFUND_ACCOUNTS, PREFUND_AMOUNT
    ).get_genesis_block()


def _build_service(pool, pow_workers: int, stop_event):
    genesis = _genesis()
    pow_service = SHA256ProofOfWork()
    blockchain = FakeBlockchainRepository([genesis])
    message_sender = MagicMock()
    message_sender.broadcast = AsyncMock()
    block_validator = DefaultBlockValidator(
        pow_service,
        DefaultTransactionValidator(CryptographyVerifier()),
        DIFFICULTY,
        MINING_REWARD,
        PREFUND_AMOUNT,
    )
    service = MiningService(
        blockchain,
        FakeTransactionRepository(),
        pow_service,
        block_validator,
        message_sender,
        pool=pool,
        difficulty=DIFFICULTY,
        min_transactions_per_block=0,
        block_interval_seconds=0.0,
        mining_reward=MINING_REWARD,
        mining_address=MINING_ADDRESS,
        chain_lock=asyncio.Lock(),
        pow_workers=pow_workers,
        stop_event=stop_event,
    )
    return service, blockchain, message_sender, pow_service


def _parallel_service(env: PowEnv):
    return _build_service(env.pool, WORKERS, env.stop_event)


async def _try_mine_bounded(service: MiningService) -> None:
    service._last_attempt = None
    await asyncio.wait_for(service.try_mine(), BOUND_SECONDS)


async def test_try_mine_launches_n_concurrent_tasks_and_appends_valid_block(
    monkeypatch, pow_env
):
    monkeypatch.setattr(proof_of_work, "mine_slice", doubles.barrier_mine_slice)
    service, blockchain, message_sender, pow_service = _parallel_service(pow_env)

    ticks = 0
    done = asyncio.Event()

    async def ticker() -> None:
        nonlocal ticks
        while not done.is_set():
            await asyncio.sleep(0.01)
            ticks += 1

    ticker_task = asyncio.create_task(ticker())
    try:
        await _try_mine_bounded(service)
    finally:
        done.set()
        await ticker_task

    # La barrera de N partes solo se cruza si las N tareas corren a la vez.
    assert pow_env.started.value == WORKERS
    pids = list(pow_env.pids)
    assert len(set(pids)) == WORKERS
    assert os.getpid() not in pids
    assert ticks >= 3  # el event loop no quedó bloqueado

    assert len(blockchain.chain) == 2
    mined = blockchain.chain[-1]
    assert pow_service.verify(mined) is True
    assert mined.nonce % WORKERS == doubles.WINNER
    message_sender.broadcast.assert_awaited_once()


async def test_losers_stop_via_event_within_bound(monkeypatch, pow_env):
    monkeypatch.setattr(proof_of_work, "mine_slice", doubles.barrier_mine_slice)
    service, blockchain, _, _ = _parallel_service(pow_env)

    await _try_mine_bounded(service)

    assert len(blockchain.chain) == 2
    # Los perdedores terminaron por Event (no por el tope de 10 s del doble) y
    # el intento esperó a las N tareas.
    assert pow_env.stopped.value == WORKERS - 1
    assert pow_env.stop_event.is_set()


async def test_second_attempt_clears_event_after_drain(monkeypatch, pow_env):
    monkeypatch.setattr(proof_of_work, "mine_slice", doubles.barrier_mine_slice)
    service, blockchain, _, pow_service = _parallel_service(pow_env)
    await _try_mine_bounded(service)
    assert pow_env.stop_event.is_set()

    # Segundo intento con la búsqueda real sobre el mismo pool (Event ya activo).
    monkeypatch.setattr(proof_of_work, "mine_slice", doubles.real_mine_slice)
    await _try_mine_bounded(service)

    assert len(blockchain.chain) == 3
    assert pow_service.verify(blockchain.chain[-1]) is True


async def test_cancel_try_mine_sets_event_and_drains_workers(monkeypatch, pow_env):
    monkeypatch.setattr(proof_of_work, "mine_slice", doubles.never_finds_mine_slice)
    service, blockchain, _, _ = _parallel_service(pow_env)
    service._last_attempt = None

    task = asyncio.create_task(service.try_mine())
    await wait_until(lambda: pow_env.started.value == WORKERS, timeout=BOUND_SECONDS)
    task.cancel()
    await asyncio.wait([task], timeout=BOUND_SECONDS)

    assert task.cancelled()
    assert pow_env.stopped.value == WORKERS
    assert pow_env.stop_event.is_set()
    assert len(blockchain.chain) == 1

    monkeypatch.setattr(proof_of_work, "mine_slice", doubles.real_mine_slice)
    await _try_mine_bounded(service)
    assert len(blockchain.chain) == 2


async def test_all_tasks_return_none_ends_attempt_without_append(monkeypatch, pow_env):
    monkeypatch.setattr(proof_of_work, "mine_slice", doubles.none_mine_slice)
    service, blockchain, message_sender, _ = _parallel_service(pow_env)

    await _try_mine_bounded(service)

    assert len(blockchain.chain) == 1
    message_sender.broadcast.assert_not_called()


async def test_worker_exception_is_logged_and_raised(monkeypatch, pow_env, caplog):
    monkeypatch.setattr(proof_of_work, "mine_slice", doubles.failing_mine_slice)
    service, blockchain, _, _ = _parallel_service(pow_env)
    caplog.set_level(logging.INFO, logger="mining")

    with pytest.raises(ValueError, match="boom"):
        await _try_mine_bounded(service)

    assert pow_env.stopped.value == WORKERS - 1
    assert any(
        record.levelno == logging.ERROR and "worker_residue=1" in record.getMessage()
        for record in caplog.records
    )
    assert len(blockchain.chain) == 1

    monkeypatch.setattr(proof_of_work, "mine_slice", doubles.real_mine_slice)
    await _try_mine_bounded(service)
    assert len(blockchain.chain) == 2


async def test_broken_process_pool_is_not_swallowed(monkeypatch, pow_env):
    monkeypatch.setattr(proof_of_work, "mine_slice", doubles.crashing_mine_slice)
    service, blockchain, _, _ = _parallel_service(pow_env)

    with pytest.raises(BrokenProcessPool):
        await _try_mine_bounded(service)

    assert len(blockchain.chain) == 1


async def test_tip_change_with_parallel_workers_does_not_append(pow_env):
    service, blockchain, message_sender, pow_service = _parallel_service(pow_env)
    genesis = blockchain.chain[0]
    coinbase = Transaction(
        id=coinbase_id(1, MINING_ADDRESS, MINING_REWARD),
        sender_id="COINBASE",
        receiver_id=MINING_ADDRESS,
        amount=MINING_REWARD,
        signature=b"",
        public_key=b"",
    )
    competing = _mine_block(
        pow_service, 1, genesis.hash, genesis.timestamp, [coinbase]
    )

    loop = asyncio.get_running_loop()
    original = loop.run_in_executor
    calls = 0

    # Síncrono (devuelve un Future real): con N>1 el servicio hace N llamadas sin
    # await y pasa los futures a asyncio.wait.
    def fake_run_in_executor(pool, func, *args):
        nonlocal calls
        calls += 1
        if calls == 1:
            blockchain.chain.append(competing)
        return original(pool, func, *args)

    loop.run_in_executor = fake_run_in_executor  # type: ignore[method-assign]
    try:
        await _try_mine_bounded(service)
    finally:
        loop.run_in_executor = original  # type: ignore[method-assign]

    assert calls == WORKERS
    assert blockchain.chain == [genesis, competing]
    message_sender.broadcast.assert_not_called()
    assert pow_env.stop_event.is_set()


async def test_logs_workers_and_residue(monkeypatch, pow_env, caplog):
    monkeypatch.setattr(proof_of_work, "mine_slice", doubles.barrier_mine_slice)
    service, blockchain, _, _ = _parallel_service(pow_env)
    caplog.set_level(logging.INFO, logger="mining")

    await _try_mine_bounded(service)

    messages = [record.getMessage() for record in caplog.records]
    started = [m for m in messages if m.startswith("mining: iniciado")]
    completed = [m for m in messages if m.startswith("mining: completado")]
    assert len(started) == 1 and f"workers={WORKERS}" in started[0]
    residue = blockchain.chain[-1].nonce % WORKERS
    assert len(completed) == 1 and f"worker_residue={residue}" in completed[0]
    assert len(messages) == 2  # sin líneas por nonce


async def test_single_worker_path_calls_run_in_executor_with_three_args(monkeypatch):
    def forbidden_slice(*args):
        raise AssertionError("mine_slice no debe usarse con pow_workers=1")

    monkeypatch.setattr(proof_of_work, "mine_slice", forbidden_slice)
    service, blockchain, _, pow_service = _build_service(None, 1, None)

    loop = asyncio.get_running_loop()
    original = loop.run_in_executor
    seen: list[tuple] = []

    async def fake_run_in_executor(pool, func, candidate):
        seen.append((pool, func, candidate))
        return await original(pool, func, candidate)

    loop.run_in_executor = fake_run_in_executor  # type: ignore[method-assign]
    try:
        await _try_mine_bounded(service)
    finally:
        loop.run_in_executor = original  # type: ignore[method-assign]

    assert len(seen) == 1
    pool, func, _ = seen[0]
    assert pool is None
    assert func == pow_service.mine
    assert len(blockchain.chain) == 2


def test_constructor_requires_pool_and_event_for_parallel(pow_env):
    with pytest.raises(ValueError):
        _build_service(None, WORKERS, pow_env.stop_event)
    with pytest.raises(ValueError):
        _build_service(pow_env.pool, WORKERS, None)
    _build_service(pow_env.pool, WORKERS, pow_env.stop_event)
    _build_service(None, 1, None)


@pytest.mark.parametrize("invalid", [0, -1])
def test_constructor_rejects_invalid_pow_workers(invalid):
    with pytest.raises(ValueError):
        _build_service(None, invalid, None)
