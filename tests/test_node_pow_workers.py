"""Tests del wiring de PoW paralelo en el bootstrap y en un nodo real."""

import dataclasses
import logging
from pathlib import Path

import pytest

from main.bootstrap.node_bootstrap import build_pow_pool
from main.wallet.key_store import KeyStore
from main.wallet.tx_builder import build_signed_transaction
from tests.node_test_helpers import (
    GENESIS_PREFUND_ACCOUNTS,
    GENESIS_SEED,
    NodeCluster,
    async_http_post_tx,
    build_node_config,
    chain_repo,
    free_port,
    wait_for_peers,
    wait_until,
)
from tests.pow_parallel_doubles import probe_stop_requested


def test_build_pow_pool_shares_event_with_workers():
    pool, stop_event = build_pow_pool(2)
    try:
        assert pool.submit(probe_stop_requested).result(timeout=10) is False
        stop_event.set()
        assert pool.submit(probe_stop_requested).result(timeout=10) is True
    finally:
        pool.shutdown(wait=True, cancel_futures=True)


@pytest.mark.parametrize("invalid", [0, -1])
def test_build_pow_pool_rejects_non_positive_workers(invalid):
    with pytest.raises(ValueError):
        build_pow_pool(invalid)


class _ListHandler(logging.Handler):
    def __init__(self) -> None:
        super().__init__(level=logging.INFO)
        self.messages: list[str] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.messages.append(record.getMessage())


async def test_node_mines_block_with_parallel_workers_and_logs_workers(tmp_path: Path):
    workers = 3
    config, db_path, _ = build_node_config(
        tmp_path,
        "node-pow",
        free_port(),
        free_port(),
        [],
        min_transactions_per_block=1,
        block_interval_seconds=3600.0,
    )
    config = dataclasses.replace(config, pow_workers=workers)

    # configure_logging limpia los handlers del root al arrancar el primer nodo,
    # por eso no se usa caplog: el handler se cuelga del logger "mining".
    handler = _ListHandler()
    mining_logger = logging.getLogger("mining")
    previous_level = mining_logger.level
    mining_logger.addHandler(handler)
    mining_logger.setLevel(logging.INFO)

    cluster = NodeCluster()
    await cluster.start(config)
    try:
        await wait_for_peers(config.http_port, min_peers=0)
        sender, receiver = KeyStore.derive_genesis_accounts(
            GENESIS_SEED, GENESIS_PREFUND_ACCOUNTS
        )[:2]
        tx = build_signed_transaction(sender, receiver.id, amount=10)
        status, body = await async_http_post_tx(config.http_port, tx)
        assert status == 200 and body["accepted"] is True

        repo = chain_repo(db_path)
        await wait_until(lambda: repo.get_height() >= 1, timeout=25.0)
    finally:
        await cluster.stop()
        mining_logger.removeHandler(handler)
        mining_logger.setLevel(previous_level)

    assert any(f"workers={workers}" in m for m in handler.messages)
    assert any("worker_residue=" in m for m in handler.messages)
