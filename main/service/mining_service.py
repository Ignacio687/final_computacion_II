"""Servicio de minado: arma bloque candidato, ejecuta PoW en ProcessPoolExecutor."""

import asyncio
import sqlite3
from concurrent.futures import Executor
from datetime import datetime, timezone
from multiprocessing.synchronize import Event as StopEvent

from main.application.interfaces.block_validator import IBlockValidator
from main.application.interfaces.blockchain_repository import IBlockchainRepository
from main.application.interfaces.message_sender import IMessageSender
from main.application.interfaces.proof_of_work import IProofOfWork, MiningResult
from main.application.interfaces.transaction_repository import ITransactionRepository
from main.domain.models.block import Block
from main.domain.models.message import Message, MessageType
from main.domain.models.payloads import NewBlockPayload
from main.domain.models.transaction import Transaction
from main.infrastructure.logging.node_logger import get_logger, trunc
from main.infrastructure.mining import proof_of_work as pow_module
from main.infrastructure.serialization.canonical import coinbase_id
from main.infrastructure.validation.block_validator import (
    DefaultBlockValidator,
    balances_from_chain,
)
from main.repository.dto.mappers import block_to_dto

logger = get_logger("mining")


class MiningService:
    def __init__(
        self,
        blockchain_repository: IBlockchainRepository,
        transaction_repository: ITransactionRepository,
        proof_of_work: IProofOfWork,
        block_validator: IBlockValidator,
        message_sender: IMessageSender,
        pool: Executor,
        difficulty: int,
        min_transactions_per_block: int,
        block_interval_seconds: float,
        mining_reward: int,
        mining_address: str,
        chain_lock: asyncio.Lock,
        pow_workers: int = 1,
        stop_event: StopEvent | None = None,
    ) -> None:
        if pow_workers < 1:
            raise ValueError("pow_workers debe ser >= 1")
        if pow_workers > 1 and (pool is None or stop_event is None):
            raise ValueError(
                "pow_workers > 1 requiere un pool real y el stop_event del bootstrap"
            )
        self._blockchain_repository = blockchain_repository
        self._transaction_repository = transaction_repository
        self._proof_of_work = proof_of_work
        self._block_validator = block_validator
        self._message_sender = message_sender
        self._pool = pool
        self._difficulty = difficulty
        self._min_transactions_per_block = min_transactions_per_block
        self._block_interval_seconds = block_interval_seconds
        self._mining_reward = mining_reward
        self._mining_address = mining_address
        self._chain_lock = chain_lock
        self._pow_workers = pow_workers
        self._stop_event = stop_event
        self._inflight: list[asyncio.Future] = []
        self._last_attempt: float | None = None
        self._running = False
        self._task: asyncio.Task | None = None

    async def try_mine(self) -> None:
        now = asyncio.get_running_loop().time()
        mempool = self._transaction_repository.get_mempool()
        interval_elapsed = (
            self._last_attempt is None
            or now - self._last_attempt >= self._block_interval_seconds
        )
        enough_txs = len(mempool) >= self._min_transactions_per_block
        if not interval_elapsed and not enough_txs:
            return
        self._last_attempt = now

        last_block = self._blockchain_repository.get_last_block()
        if last_block is None:
            return

        logger.info(
            "mining: iniciado block_id=%s mempool=%d txs workers=%d",
            last_block.id + 1,
            len(mempool),
            self._pow_workers,
        )

        tip_id = last_block.id
        tip_hash = last_block.hash
        block_id = tip_id + 1
        coinbase = Transaction(
            id=coinbase_id(block_id, self._mining_address, self._mining_reward),
            sender_id="COINBASE",
            receiver_id=self._mining_address,
            amount=self._mining_reward,
            signature=b"",
            public_key=b"",
        )
        candidate = Block(
            id=block_id,
            last_hash=tip_hash,
            hash="",
            timestamp=datetime.now(timezone.utc),
            target=self._difficulty,
            nonce=0,
            transactions=[coinbase, *mempool],
        )

        if self._pow_workers == 1:
            loop = asyncio.get_running_loop()
            result = await loop.run_in_executor(
                self._pool, self._proof_of_work.mine, candidate
            )
            residue = 0
        else:
            winner = await self._mine_parallel(candidate)
            if winner is None:
                logger.info(
                    "mining: sin hallazgo block_id=%s workers=%d (intento abortado)",
                    candidate.id,
                    self._pow_workers,
                )
                return
            residue, result = winner
        candidate.nonce = result.nonce
        candidate.hash = result.block_hash

        inserted = False
        async with self._chain_lock:
            tip = self._blockchain_repository.get_last_block()
            if tip is None or tip.id != tip_id or tip.hash != tip_hash:
                logger.debug(
                    "mining: tip cambió durante PoW, descartando candidato "
                    "worker_residue=%d",
                    residue,
                )
                return
            if candidate.id != tip.id + 1 or candidate.last_hash != tip.hash:
                return
            if not self._is_candidate_valid(candidate, tip):
                logger.warning(
                    "mining: candidato inválido block_id=%s hash=%s",
                    candidate.id,
                    trunc(candidate.hash),
                )
                return

            if not self._blockchain_repository.append_block(candidate):
                logger.warning(
                    "mining: bloque duplicado al minar block_id=%s",
                    candidate.id,
                )
                return
            inserted = True
            tx_ids = [tx.id for tx in candidate.transactions]
            self._transaction_repository.remove_from_mempool(tx_ids)

        if inserted:
            logger.info(
                "mining: completado block_id=%s hash=%s nonce=%s worker_residue=%d",
                candidate.id,
                trunc(candidate.hash),
                candidate.nonce,
                residue,
            )
            await self._message_sender.broadcast(
                Message(
                    type=MessageType.NEW_BLOCK,
                    payload=NewBlockPayload(block=block_to_dto(candidate)),
                )
            )

    async def _mine_parallel(self, candidate: Block) -> tuple[int, MiningResult] | None:
        """Lanza N tareas de `mine_slice` sobre el mismo candidato.

        Devuelve (residuo, resultado) del primer hallazgo válido, o None si todas
        terminaron sin hallazgo. Siempre señaliza stop y espera a las N tareas."""
        stop_event = self._require_stop_event()
        await self._drain_inflight()
        stop_event.clear()

        loop = asyncio.get_running_loop()
        futures = [
            loop.run_in_executor(
                self._pool, pow_module.mine_slice, candidate, i, self._pow_workers
            )
            for i in range(self._pow_workers)
        ]
        self._inflight = futures
        raised: BaseException | None = None
        try:
            return await self._first_valid(futures)
        except Exception as error:
            raised = error
            raise
        finally:
            stop_event.set()
            await asyncio.wait(futures)
            self._inflight = []
            self._log_unretrieved_errors(futures, already_raised=raised)

    def _require_stop_event(self) -> StopEvent:
        if self._stop_event is None:
            raise RuntimeError("stop_event no configurado para PoW paralelo")
        return self._stop_event

    async def _drain_inflight(self) -> None:
        """Espera a las tareas de un intento previo interrumpido durante su drenado."""
        if not self._inflight:
            return
        self._require_stop_event().set()
        await asyncio.wait(self._inflight)
        self._inflight = []

    async def _first_valid(
        self, futures: list[asyncio.Future]
    ) -> tuple[int, MiningResult] | None:
        pending = set(futures)
        while pending:
            done, pending = await asyncio.wait(
                pending, return_when=asyncio.FIRST_COMPLETED
            )
            for residue, future in enumerate(futures):
                if future not in done:
                    continue
                error = future.exception()
                if error is not None:
                    logger.error(
                        "mining: tarea de PoW falló worker_residue=%d",
                        residue,
                        exc_info=error,
                    )
                    raise error
                result = future.result()
                if result is not None:
                    return residue, result
        return None

    @staticmethod
    def _log_unretrieved_errors(
        futures: list[asyncio.Future], already_raised: BaseException | None
    ) -> None:
        """Registra errores de tareas que no se propagaron (evita 'never retrieved')."""
        for residue, future in enumerate(futures):
            if future.cancelled():
                continue
            error = future.exception()
            if error is not None and error is not already_raised:
                logger.warning(
                    "mining: tarea de PoW terminó con error worker_residue=%d: %r",
                    residue,
                    error,
                )

    def _is_candidate_valid(self, candidate: Block, tip: Block) -> bool:
        if isinstance(self._block_validator, DefaultBlockValidator):
            balances = balances_from_chain(self._blockchain_repository.get_chain())
            return self._block_validator.validate_with_balances(
                candidate,
                tip.hash,
                balances,
                previous_timestamp=tip.timestamp,
            )
        return self._block_validator.validate(candidate, tip.hash)

    async def start_loop(self) -> None:
        self._running = True
        while self._running:
            try:
                await self.try_mine()
            except sqlite3.IntegrityError:
                logger.warning("Bloque duplicado al minar; se descarta el candidato")
            except Exception:
                logger.exception("Error inesperado en el loop de minado")
            await asyncio.sleep(1.0)

    async def stop_loop(self) -> None:
        self._running = False
        if self._task is not None:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
            self._task = None
