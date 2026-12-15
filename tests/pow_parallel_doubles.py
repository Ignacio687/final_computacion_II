"""Dobles de `mine_slice` para tests de PoW paralelo.

Viven a nivel de módulo para ser picklables por referencia (se ejecutan en los
procesos hijo del ProcessPoolExecutor). El estado compartido (barrera, contadores)
llega por el initializer del pool, igual que el Event de producción."""

import os
import time

from main.infrastructure.mining import proof_of_work

# Capturado al importar, antes de cualquier monkeypatch de `mine_slice`.
REAL_MINE_SLICE = proof_of_work.mine_slice

WINNER = 1
WAIT_CAP_SECONDS = 10.0
BARRIER_TIMEOUT_SECONDS = 10
WINNER_DELAY_SECONDS = 0.2

_barrier = None
_pids = None
_started = None
_stopped = None


def init_test_worker(stop_event, barrier, pids, started, stopped) -> None:
    """Initializer de test: el real de producción + estado compartido de los dobles."""
    global _barrier, _pids, _started, _stopped
    proof_of_work.init_pow_worker(stop_event)
    _barrier, _pids, _started, _stopped = barrier, pids, started, stopped


def _increment(counter) -> None:
    with counter.get_lock():
        counter.value += 1


def _wait_for_stop() -> None:
    """Espera el Event (con tope) y cuenta la tarea como detenida por stop."""
    deadline = time.monotonic() + WAIT_CAP_SECONDS
    while not proof_of_work.is_stop_requested():
        if time.monotonic() > deadline:
            raise TimeoutError("el stop_event nunca se activó")
        time.sleep(0.005)
    _increment(_stopped)


def barrier_mine_slice(candidate, start, step):
    """Cruza la barrera de N tareas; gana `WINNER`, el resto espera el Event."""
    _pids[start] = os.getpid()
    _increment(_started)
    _barrier.wait(timeout=BARRIER_TIMEOUT_SECONDS)
    if start == WINNER:
        time.sleep(WINNER_DELAY_SECONDS)  # trabajo simulado: el loop debe seguir libre
        return REAL_MINE_SLICE(candidate, start, step)
    _wait_for_stop()
    return None


def real_mine_slice(candidate, start, step):
    """`mine_slice` real. Los hijos del pool heredan (fork) el monkeypatch vigente al
    crearse, por lo que deshacerlo en el padre no les llega: para volver al
    comportamiento real en un pool ya usado se parchea con este doble."""
    return REAL_MINE_SLICE(candidate, start, step)


def never_finds_mine_slice(candidate, start, step):
    """Nadie gana: todas esperan el Event."""
    _pids[start] = os.getpid()
    _increment(_started)
    _wait_for_stop()
    return None


def failing_mine_slice(candidate, start, step):
    """`WINNER` lanza ValueError tras la barrera; el resto espera el Event."""
    _increment(_started)
    _barrier.wait(timeout=BARRIER_TIMEOUT_SECONDS)
    if start == WINNER:
        raise ValueError("boom")
    _wait_for_stop()
    return None


def crashing_mine_slice(candidate, start, step):
    """`WINNER` mata su proceso tras la barrera (BrokenProcessPool)."""
    _increment(_started)
    _barrier.wait(timeout=BARRIER_TIMEOUT_SECONDS)
    if start == WINNER:
        os._exit(1)
    _wait_for_stop()
    return None


def none_mine_slice(candidate, start, step):
    """Termina sin hallazgo de inmediato."""
    return None


def probe_stop_requested() -> bool:
    return proof_of_work.is_stop_requested()
