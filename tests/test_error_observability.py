"""Tests de observabilidad de errores (RF-02/RF-03, CA-02/CA-03)."""

import asyncio
import logging
import struct
from unittest.mock import AsyncMock, MagicMock

import pytest

from main.domain.models.message import Message, MessageType
from main.domain.models.payloads import GetChainPayload
from main.domain.models.transaction import Transaction
from main.infrastructure.persistence.sqlite.transaction_repository import (
    SQLiteTransactionRepository,
)
from main.infrastructure.tcp.frame_limits import MAX_FRAME_BYTES
from main.infrastructure.tcp.tcp_message_receiver import TCPMessageReceiver
from main.infrastructure.tcp.tcp_message_sender import TCPMessageSender, _PeerConnection
from main.infrastructure.validation.chain_verification_dispatcher import (
    ChainVerificationDispatcher,
)
from tests.node_test_helpers import free_port


@pytest.mark.asyncio
async def test_ca02_incoming_invalid_frame_logs_protocolo(codec, signer, caplog):
    port = free_port()
    sender = TCPMessageSender(
        peers=[],
        signer=signer,
        codec=codec,
        node_id="node-a",
        listen_port=port,
        reconnect_delay_seconds=1.0,
    )
    receiver = TCPMessageReceiver(
        "127.0.0.1",
        port,
        codec,
        "node-b",
        port,
        sender,
        signer.get_public_key(),
        [],
    )
    await receiver.start()
    writer = None
    try:
        reader, writer = await asyncio.open_connection("127.0.0.1", port)
        oversized = MAX_FRAME_BYTES + 1
        with caplog.at_level(logging.INFO, logger="tcp"):
            writer.write(struct.pack(">I", oversized))
            await writer.drain()
            with pytest.raises((asyncio.IncompleteReadError, ConnectionResetError, OSError)):
                await asyncio.wait_for(reader.readexactly(1), timeout=2.0)
            await asyncio.sleep(0.05)

        matches = [
            r
            for r in caplog.records
            if r.levelno >= logging.INFO
            and "categoría=protocolo" in r.getMessage()
            and "sobre inválido" in r.getMessage()
        ]
        assert matches, f"esperado log protocolo, records={caplog.records!r}"
        message = matches[0].getMessage()
        assert "peer=" in message and "127.0.0.1" in message
        assert "motivo=" in message
        assert "MAX_FRAME_BYTES" in message
        assert reader.at_eof()
    finally:
        if writer is not None:
            writer.close()
            try:
                await writer.wait_closed()
            except Exception:
                pass
        await receiver.stop()


@pytest.mark.asyncio
async def test_ca02_outgoing_invalid_frame_logs_protocolo_and_stops(codec, signer, caplog):
    sender = TCPMessageSender(
        peers=[],
        signer=signer,
        codec=codec,
        node_id="node-a",
        listen_port=9000,
        reconnect_delay_seconds=1.0,
    )
    handler = AsyncMock()
    sender.set_handler(handler)

    reader = MagicMock()
    writer = MagicMock()
    conn = _PeerConnection(
        host="127.0.0.1",
        port=9100,
        reader=reader,
        writer=writer,
        node_id="peer-out",
        public_key=signer.get_public_key(),
        handshake_done=True,
    )
    sender._running = True

    call_count = {"n": 0}

    async def failing_read(_conn, _peer_public_key):
        call_count["n"] += 1
        if call_count["n"] == 1:
            raise ValueError("Firma inválida en el sobre TCP")
        raise AssertionError("no debería leer frames posteriores")

    sender._read_message = failing_read  # type: ignore[method-assign]

    with caplog.at_level(logging.INFO, logger="tcp"):
        await sender._read_loop(conn)

    matches = [
        r
        for r in caplog.records
        if r.levelno >= logging.INFO
        and "categoría=protocolo" in r.getMessage()
        and "sobre inválido" in r.getMessage()
    ]
    assert matches
    message = matches[0].getMessage()
    assert "peer=127.0.0.1:9100" in message
    assert "node_id=peer-out" in message
    assert "Firma inválida" in message
    assert call_count["n"] == 1
    handler.assert_not_called()


@pytest.mark.asyncio
async def test_ca03_broadcast_failure_logs_comunicacion(codec, signer, caplog):
    sender = TCPMessageSender(
        peers=[],
        signer=signer,
        codec=codec,
        node_id="node-a",
        listen_port=9000,
        reconnect_delay_seconds=1.0,
    )
    reader = MagicMock()
    writer = MagicMock()
    conn = _PeerConnection(
        host="10.0.0.2",
        port=9200,
        reader=reader,
        writer=writer,
        node_id="peer-b",
        public_key=signer.get_public_key(),
        handshake_done=True,
    )
    sender._outgoing["10.0.0.2:9200"] = conn

    async def failing_write(_conn, _message, *, for_handshake=False):
        raise OSError("broken pipe")

    sender._write_message = failing_write  # type: ignore[method-assign]
    message = Message(type=MessageType.GET_CHAIN, payload=GetChainPayload(since_height=0))

    with caplog.at_level(logging.WARNING, logger="tcp"):
        await sender.broadcast(message)

    matches = [
        r
        for r in caplog.records
        if r.levelno >= logging.WARNING
        and "categoría=comunicación" in r.getMessage()
        and "fallo en broadcast" in r.getMessage()
    ]
    assert matches
    text = matches[0].getMessage()
    assert "peer=10.0.0.2:9200" in text
    assert "node_id=peer-b" in text
    assert "broken pipe" in text


@pytest.mark.asyncio
async def test_ca03_chain_verify_exception_logs_validacion(caplog):
    chain_verifier = MagicMock()
    chain_verifier.verify_chain.side_effect = RuntimeError("boom verify")
    dispatcher = ChainVerificationDispatcher(chain_verifier, workers=1)
    dispatcher.start()
    try:
        with caplog.at_level(logging.WARNING, logger="validation"):
            result = await dispatcher.verify([])
        assert result is False
        matches = [
            r
            for r in caplog.records
            if r.levelno >= logging.WARNING
            and "categoría=validación" in r.getMessage()
        ]
        assert matches
        assert "boom verify" in matches[0].getMessage()
    finally:
        dispatcher.stop()


def test_ca03_mempool_integrity_error_logs_persistencia(tmp_path, caplog):
    db_path = str(tmp_path / "obs.db")
    repo = SQLiteTransactionRepository(db_path)
    tx = Transaction(
        id="dup-tx-id-001",
        sender_id="a" * 64,
        receiver_id="b" * 64,
        amount=10,
        signature=b"\xaa",
        public_key=b"\xbb",
    )
    repo.add_to_mempool(tx)
    with caplog.at_level(logging.WARNING, logger="tx"):
        repo.add_to_mempool(tx)

    matches = [
        r
        for r in caplog.records
        if r.levelno >= logging.WARNING
        and "categoría=persistencia" in r.getMessage()
        and "IntegrityError" in r.getMessage()
    ]
    assert matches
    text = matches[0].getMessage()
    assert "tx_id=" in text
    assert "dup-tx-id" in text
    assert len(repo.get_mempool()) == 1
