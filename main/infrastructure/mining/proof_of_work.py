"""Adaptador: PoW con SHA-256."""

from collections.abc import Callable
from multiprocessing.synchronize import Event as StopEvent

from main.application.interfaces.proof_of_work import IProofOfWork, MiningResult
from main.domain.models.block import Block
from main.infrastructure.serialization.canonical import block_hash

COINBASE_SENDER = "COINBASE"
GENESIS_SENDER = "GENESIS"

# Cada cuántos nonces consulta el stop un worker (Event.is_set() toma un lock;
# a ~0,8 µs por hash, 10_000 nonces son ≈ 8 ms entre chequeos).
STOP_CHECK_INTERVAL = 10_000

_stop_event: StopEvent | None = None


def init_pow_worker(stop_event: StopEvent) -> None:
    """Initializer del ProcessPoolExecutor: se ejecuta una vez por proceso hijo."""
    global _stop_event
    _stop_event = stop_event


def is_stop_requested() -> bool:
    if _stop_event is None:
        raise RuntimeError("init_pow_worker no fue ejecutado en este proceso")
    return _stop_event.is_set()


def _scan_stride(
    candidate: Block,
    start: int,
    step: int,
    should_stop: Callable[[], bool] | None,
    check_every: int,
) -> MiningResult | None:
    """Prueba nonces start, start+step, ... y devuelve el primero válido.

    Consulta `should_stop` antes de cada tramo de `check_every` nonces; si pide
    parar devuelve None."""
    if step < 1:
        raise ValueError("step debe ser >= 1")
    if not 0 <= start < step:
        raise ValueError("start debe cumplir 0 <= start < step")
    if check_every < 1:
        raise ValueError("check_every debe ser >= 1")

    tx_ids = [tx.id for tx in candidate.transactions]
    timestamp_epoch = candidate.timestamp.timestamp()
    prefix = "0" * candidate.target
    span = step * check_every
    base = start
    while True:
        if should_stop is not None and should_stop():
            return None
        for nonce in range(base, base + span, step):
            computed = block_hash(
                candidate.last_hash,
                timestamp_epoch,
                candidate.target,
                nonce,
                tx_ids,
            )
            if computed.startswith(prefix):
                return MiningResult(nonce=nonce, block_hash=computed)
        base += span


def mine_slice(block_candidate: Block, start: int, step: int) -> MiningResult | None:
    """Búsqueda por stride para el worker `start` de `step` (N>1).

    Función de módulo (picklable por referencia) y punto de inyección de tests.
    Lee el Event de stop fijado por `init_pow_worker`; None = stop observado."""
    return _scan_stride(
        block_candidate, start, step, is_stop_requested, STOP_CHECK_INTERVAL
    )


class SHA256ProofOfWork(IProofOfWork):
    """Implementación de IProofOfWork. La dificultad viene en cada bloque (block.target)
    como cantidad de ceros hex iniciales requeridos en el hash."""

    def mine(self, block_candidate: Block) -> MiningResult:
        result = _scan_stride(block_candidate, 0, 1, None, STOP_CHECK_INTERVAL)
        if result is None:
            raise RuntimeError("mine terminó sin resultado")
        return result

    def verify(self, block: Block) -> bool:
        tx_ids = [tx.id for tx in block.transactions]
        timestamp_epoch = block.timestamp.timestamp()
        computed = block_hash(
            block.last_hash,
            timestamp_epoch,
            block.target,
            block.nonce,
            tx_ids,
        )
        if computed != block.hash:
            return False
        return block.hash.startswith("0" * block.target)
