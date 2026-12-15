"""Tests 1.5: PoW (doc/protocolo.md §5.2)."""

import multiprocessing
from datetime import datetime, timezone

import pytest

from main.domain.models.block import Block
from main.domain.models.transaction import Transaction
from main.infrastructure.mining import proof_of_work
from main.infrastructure.mining.proof_of_work import (
    SHA256ProofOfWork,
    _scan_stride,
    init_pow_worker,
    mine_slice,
)
from main.infrastructure.serialization.canonical import coinbase_id


def _coinbase(height: int, mining_address: str, reward: int) -> Transaction:
    return Transaction(
        id=coinbase_id(height, mining_address, reward),
        sender_id="COINBASE",
        receiver_id=mining_address,
        amount=reward,
        signature=b"",
        public_key=b"",
    )


def _candidate_block(target: int = 1) -> Block:
    mining_address = "m" * 64
    return Block(
        id=1,
        last_hash="a" * 64,
        hash="",
        timestamp=datetime.fromtimestamp(1700000000.0, tz=timezone.utc),
        target=target,
        nonce=0,
        transactions=[_coinbase(1, mining_address, 50)],
    )


def test_mine_returns_valid_pow():
    pow_service = SHA256ProofOfWork()
    candidate = _candidate_block(target=1)
    result = pow_service.mine(candidate)
    candidate.nonce = result.nonce
    candidate.hash = result.block_hash
    assert result.block_hash.startswith("0" * candidate.target)
    assert pow_service.verify(candidate) is True


def test_verify_rejects_tampered_hash_or_nonce():
    pow_service = SHA256ProofOfWork()
    candidate = _candidate_block(target=1)
    result = pow_service.mine(candidate)
    candidate.nonce = result.nonce
    candidate.hash = result.block_hash

    tampered_hash = Block(
        id=candidate.id,
        last_hash=candidate.last_hash,
        hash="f" * 64,
        timestamp=candidate.timestamp,
        target=candidate.target,
        nonce=candidate.nonce,
        transactions=candidate.transactions,
    )
    assert pow_service.verify(tampered_hash) is False

    tampered_nonce = Block(
        id=candidate.id,
        last_hash=candidate.last_hash,
        hash=candidate.hash,
        timestamp=candidate.timestamp,
        target=candidate.target,
        nonce=candidate.nonce + 1,
        transactions=candidate.transactions,
    )
    assert pow_service.verify(tampered_nonce) is False


@pytest.fixture
def restore_stop_event():
    previous = proof_of_work._stop_event
    yield
    proof_of_work._stop_event = previous


def test_stride_workers_cover_contiguous_range_without_overlap(monkeypatch):
    workers, check_every, chunks = 4, 50, 2
    tried: list[int] = []

    def fake_block_hash(last_hash, timestamp_epoch, target, nonce, tx_ids):
        tried.append(nonce)
        return "f" * 64

    monkeypatch.setattr(proof_of_work, "block_hash", fake_block_hash)
    candidate = _candidate_block(target=1)

    per_residue: list[set[int]] = []
    for start in range(workers):
        tried.clear()
        calls = iter([False] * chunks + [True])
        result = _scan_stride(
            candidate, start, workers, lambda: next(calls), check_every
        )
        assert result is None
        assert len(tried) == chunks * check_every
        assert all(nonce % workers == start for nonce in tried)
        per_residue.append(set(tried))

    for i in range(workers):
        for j in range(i + 1, workers):
            assert per_residue[i].isdisjoint(per_residue[j])
    assert set().union(*per_residue) == set(range(workers * chunks * check_every))


def test_stride_first_hit_per_residue_matches_sequential_minimum():
    workers = 4
    candidate = _candidate_block(target=2)
    pow_service = SHA256ProofOfWork()

    hits = []
    for start in range(workers):
        result = _scan_stride(candidate, start, workers, None, 100)
        assert result is not None
        assert result.nonce % workers == start
        assert result.block_hash.startswith("00")
        candidate.nonce = result.nonce
        candidate.hash = result.block_hash
        assert pow_service.verify(candidate) is True
        hits.append(result.nonce)

    assert min(hits) == pow_service.mine(_candidate_block(target=2)).nonce


def test_mine_slice_returns_none_when_stop_already_set(restore_stop_event):
    event = multiprocessing.get_context().Event()
    event.set()
    init_pow_worker(event)
    assert mine_slice(_candidate_block(target=1), 0, 2) is None


def test_mine_slice_returns_result_when_not_set(restore_stop_event):
    init_pow_worker(multiprocessing.get_context().Event())
    candidate = _candidate_block(target=1)
    result = mine_slice(candidate, 1, 3)
    assert result is not None
    assert result.nonce % 3 == 1
    candidate.nonce = result.nonce
    candidate.hash = result.block_hash
    assert SHA256ProofOfWork().verify(candidate) is True


def test_mine_slice_without_initializer_raises_runtime_error(restore_stop_event):
    proof_of_work._stop_event = None
    with pytest.raises(RuntimeError, match="init_pow_worker"):
        mine_slice(_candidate_block(target=1), 0, 2)


@pytest.mark.parametrize(
    ("start", "step", "check_every"),
    [(0, 0, 10), (2, 2, 10), (-1, 2, 10), (0, 2, 0)],
)
def test_scan_stride_rejects_invalid_arguments(start, step, check_every):
    with pytest.raises(ValueError):
        _scan_stride(_candidate_block(target=1), start, step, None, check_every)
