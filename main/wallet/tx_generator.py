"""Generador de transacciones de prueba (modo --generator).

Alimenta la red con tráfico sin usuarios reales. Para que las transacciones sean válidas,
parte de las cuentas pre-fondeadas del génesis (derivadas de la semilla compartida, ver
doc/protocolo.md §8) y va moviendo fondos entre ellas y nuevas cuentas.

Flujo:
1. Derivar las cuentas pre-fondeadas con KeyStore.derive_genesis_accounts(genesis_seed, N).
2. Periódicamente (cada `interval_seconds`): elegir un emisor con saldo, un receptor y un
   monto válido (<= balance consultado al nodo), construir la tx firmada (tx_builder) y
   enviarla por POST /tx.
"""

import random
import time

from main.wallet.wallet_client import WalletClient
from main.wallet.key_store import KeyStore
from main.wallet.tx_builder import build_signed_transaction


class TransactionGenerator:
    """Genera y envía transacciones de prueba a un nodo a intervalos regulares."""

    def __init__(
        self,
        client: WalletClient,
        key_store: KeyStore,
        genesis_seed: str,
        users: int,
        interval_seconds: float,
    ) -> None:
        self._client = client
        self._key_store = key_store
        self._genesis_seed = genesis_seed
        self._users = users
        self._interval_seconds = interval_seconds
        # Reserva local de fondos en mempool: get_balance solo ve confirmadas, y con
        # PoW lento el generador se pisaba solo (doble gasto no confirmado).
        self._reserved: dict[str, int] = {}
        self._last_confirmed: dict[str, int] = {}

    def run(self) -> int:
        """Bucle de generación hasta interrupción. Devuelve el código de salida."""
        if not self._genesis_seed:
            print("El modo generador requiere --genesis-seed (o HASHCOIN_GENESIS_SEED)")
            return 1

        account_count = self._users if self._users > 0 else 5
        genesis_accounts = KeyStore.derive_genesis_accounts(
            self._genesis_seed, account_count
        )
        extra_accounts = []

        print(
            f"Generador iniciado: {len(genesis_accounts)} cuentas génesis, "
            f"intervalo={self._interval_seconds}s",
            flush=True,
        )

        try:
            while True:
                self._send_one_transaction(genesis_accounts, extra_accounts)
                time.sleep(self._interval_seconds)
        except KeyboardInterrupt:
            print(flush=True)
            return 0

    def _available_balance(self, account_id: str) -> int:
        confirmed = self._client.get_balance(account_id)
        last = self._last_confirmed.get(account_id, confirmed)
        if confirmed < last:
            # Salida confirmada en cadena: liberar reserva equivalente.
            spent = last - confirmed
            self._reserved[account_id] = max(
                0, self._reserved.get(account_id, 0) - spent
            )
        self._last_confirmed[account_id] = confirmed
        return confirmed - self._reserved.get(account_id, 0)

    def _send_one_transaction(self, genesis_accounts, extra_accounts) -> None:
        all_accounts = genesis_accounts + extra_accounts
        senders: list[tuple[object, int]] = []
        for account in all_accounts:
            available = self._available_balance(account.id)
            if available > 0:
                senders.append((account, available))

        if not senders:
            print("Sin emisores con saldo; esperando...", flush=True)
            return

        sender, available = random.choice(senders)

        # Limitar cuentas extra para no saturar GET /balance en demos largas.
        if len(all_accounts) < 2 or (
            len(extra_accounts) < max(8, self._users) and random.random() < 0.2
        ):
            receiver = self._key_store.create_account()
            extra_accounts.append(receiver)
        else:
            candidates = [acc for acc in all_accounts if acc.id != sender.id]
            receiver = random.choice(candidates)

        amount = random.randint(1, available)
        tx = build_signed_transaction(sender, receiver.id, amount)
        if self._client.submit_transaction(tx):
            self._reserved[sender.id] = self._reserved.get(sender.id, 0) + amount
            print(
                f"tx enviada: {tx.id[:12]}... "
                f"{sender.id[:12]}... -> {receiver.id[:12]}... amount={amount}",
                flush=True,
            )
        else:
            print("El nodo rechazó la transacción generada", flush=True)
