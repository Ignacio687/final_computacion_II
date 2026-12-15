"""Adaptador: persistencia de transacciones (mempool y confirmadas) en SQLite."""

import sqlite3
from typing import List

from main.application.interfaces.transaction_repository import ITransactionRepository
from main.domain.models.active_account import ActiveAccount
from main.domain.models.transaction import Transaction
from main.infrastructure.logging.node_logger import get_logger, trunc
from main.infrastructure.persistence.sqlite.blockchain_repository import (
    _connect,
    _transaction_from_row,
    ensure_schema,
)
from main.infrastructure.persistence.sqlite.db_lock import get_db_lock
from main.infrastructure.validation.transaction_validator import (
    COINBASE_SENDER,
    GENESIS_SENDER,
)
from main.repository.dto.mappers import transaction_to_dto

logger = get_logger("tx")


class SQLiteTransactionRepository(ITransactionRepository):
    def __init__(self, db_path: str) -> None:
        self._db_path = db_path
        self._lock = get_db_lock(db_path)
        ensure_schema(db_path)

    def add_to_mempool(self, tx: Transaction) -> None:
        dto = transaction_to_dto(tx)
        with self._lock:
            with _connect(self._db_path) as conn:
                row = conn.execute("SELECT COALESCE(MAX(seq), -1) + 1 FROM mempool").fetchone()
                seq = row[0]
                try:
                    conn.execute(
                        "INSERT INTO mempool "
                        "(id, seq, sender_id, receiver_id, amount, signature, public_key) "
                        "VALUES (?, ?, ?, ?, ?, ?, ?)",
                        (
                            dto.id,
                            seq,
                            dto.sender_id,
                            dto.receiver_id,
                            dto.amount,
                            dto.signature,
                            dto.public_key,
                        ),
                    )
                except sqlite3.IntegrityError as exc:
                    logger.warning(
                        "tx: IntegrityError al agregar al mempool "
                        "categoría=persistencia tx_id=%s motivo=%s",
                        trunc(dto.id),
                        exc,
                    )
                    return
                conn.commit()

    def get_mempool(self) -> List[Transaction]:
        with self._lock:
            with _connect(self._db_path) as conn:
                rows = conn.execute(
                    "SELECT id, sender_id, receiver_id, amount, signature, public_key "
                    "FROM mempool ORDER BY seq ASC"
                ).fetchall()
                return [_transaction_from_row(row) for row in rows]

    def remove_from_mempool(self, tx_ids: List[str]) -> None:
        if not tx_ids:
            return
        with self._lock:
            with _connect(self._db_path) as conn:
                placeholders = ",".join("?" for _ in tx_ids)
                conn.execute(
                    f"DELETE FROM mempool WHERE id IN ({placeholders})",
                    tx_ids,
                )
                conn.commit()

    def exists_in_mempool_or_chain(self, tx_id: str) -> bool:
        with self._lock:
            with _connect(self._db_path) as conn:
                row = conn.execute(
                    "SELECT 1 FROM mempool WHERE id = ? "
                    "UNION SELECT 1 FROM transactions WHERE id = ? LIMIT 1",
                    (tx_id, tx_id),
                ).fetchone()
                return row is not None

    def get_balance(self, address: str) -> int:
        with self._lock:
            with _connect(self._db_path) as conn:
                received = conn.execute(
                    "SELECT COALESCE(SUM(amount), 0) FROM transactions WHERE receiver_id = ?",
                    (address,),
                ).fetchone()[0]
                sent = conn.execute(
                    "SELECT COALESCE(SUM(amount), 0) FROM transactions WHERE sender_id = ?",
                    (address,),
                ).fetchone()[0]
                return int(received) - int(sent)

    def get_transactions_for_address(self, address: str, limit: int) -> List[Transaction]:
        with self._lock:
            with _connect(self._db_path) as conn:
                rows = conn.execute(
                    "SELECT t.id, t.sender_id, t.receiver_id, t.amount, t.signature, t.public_key "
                    "FROM transactions t "
                    "JOIN blocks b ON t.block_id = b.id "
                    "WHERE t.sender_id = ? OR t.receiver_id = ? "
                    "ORDER BY b.id DESC, t.position DESC "
                    "LIMIT ?",
                    (address, address, limit),
                ).fetchall()
                return [_transaction_from_row(row) for row in rows]

    def get_recent_transactions(self, limit: int) -> List[Transaction]:
        with self._lock:
            with _connect(self._db_path) as conn:
                rows = conn.execute(
                    "SELECT t.id, t.sender_id, t.receiver_id, t.amount, t.signature, t.public_key "
                    "FROM transactions t "
                    "JOIN blocks b ON t.block_id = b.id "
                    "ORDER BY b.id DESC, t.position DESC "
                    "LIMIT ?",
                    (limit,),
                ).fetchall()
                return [_transaction_from_row(row) for row in rows]

    def get_total_supply(self) -> int:
        with self._lock:
            with _connect(self._db_path) as conn:
                genesis = conn.execute(
                    "SELECT COALESCE(SUM(amount), 0) FROM transactions WHERE sender_id = ?",
                    (GENESIS_SENDER,),
                ).fetchone()[0]
                coinbase = conn.execute(
                    "SELECT COALESCE(SUM(amount), 0) FROM transactions WHERE sender_id = ?",
                    (COINBASE_SENDER,),
                ).fetchone()[0]
                return int(genesis) + int(coinbase)

    def get_active_accounts(self, limit: int) -> List[ActiveAccount]:
        if limit < 1:
            return []
        with self._lock:
            with _connect(self._db_path) as conn:
                rows = conn.execute(
                    """
                    WITH touches AS (
                        SELECT sender_id AS address, block_id, position
                        FROM transactions
                        UNION ALL
                        SELECT receiver_id, block_id, position
                        FROM transactions
                    ),
                    last_touch AS (
                        SELECT address, block_id, position,
                               ROW_NUMBER() OVER (
                                   PARTITION BY address
                                   ORDER BY block_id DESC, position DESC
                               ) AS rn
                        FROM touches
                        WHERE address NOT IN (?, ?)
                    )
                    SELECT lt.address,
                           (
                             SELECT COALESCE(SUM(amount), 0)
                             FROM transactions WHERE receiver_id = lt.address
                           ) - (
                             SELECT COALESCE(SUM(amount), 0)
                             FROM transactions WHERE sender_id = lt.address
                           ) AS balance,
                           lt.block_id
                    FROM last_touch lt
                    WHERE lt.rn = 1
                    ORDER BY lt.block_id DESC, lt.position DESC
                    LIMIT ?
                    """,
                    (GENESIS_SENDER, COINBASE_SENDER, limit),
                ).fetchall()
                return [
                    ActiveAccount(
                        address=row[0],
                        balance=int(row[1]),
                        last_block_id=int(row[2]),
                    )
                    for row in rows
                ]
