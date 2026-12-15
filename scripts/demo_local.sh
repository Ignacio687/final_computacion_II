#!/usr/bin/env bash
# Demo local HashCoin: 5 nodos + billetera generador, peers mixtos IPv4/IPv6.
#
# Uso:
#   ./scripts/demo_local.sh              # start nodos + generador + curls
#   ./scripts/demo_local.sh --reset      # limpia data de node1..5 y demo-local, luego start
#   ./scripts/demo_local.sh stop         # SIGTERM a PIDs del pidfile
#
# Timeout de salud HTTP (9081–9085): 60s.
#
# Ritmo orientativo (no exacto): difficulty 6 común a toda la red y workers de PoW
# heterogéneos por nodo (4/1/2/1/2); el tiempo por bloque depende de los workers,
# de las CPUs libres y del interval. El generador alimenta el mempool para ver
# bloques con varias txs de usuario.

set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT"

DEMO_DIR="${ROOT}/data/demo-local"
PIDFILE="${DEMO_DIR}/demo.pid"
WALLET_KEYS_DIR="${DEMO_DIR}/wallet-keys"
WALLET_LOG="${DEMO_DIR}/wallet-gen.log"
HTTP_PORTS=(9081 9082 9083 9084 9085)
TCP_PORTS=(8001 8002 8003 8004 8005)
WAIT_TIMEOUT_SECS=60
PYTHON="${PYTHON:-python3}"

# Parámetros de demo (aproximados; el PoW real varía con la suerte y la CPU).
# Con --pow-workers N, cada nodo lanza N tareas que recorren el mismo bloque con
# stride sobre el espacio de nonces. La difficulty es única para toda la red (6):
# ~16,7 M hashes esperados, ~18 s a ~0,94 M hash/s con 1 worker y ~4,5 s con 4 si
# hay CPUs libres (aproximado; depende del host y de la suerte del PoW).
# Workers por nodo (node1..node5): 4/1/2/1/2.
DIFFICULTY=6
NODE_WORKERS=(4 1 2 1 2)
MIN_TX_PER_BLOCK=12
BLOCK_INTERVAL_SECONDS=20
GENESIS_PREFUND_ACCOUNTS=8
GENERATOR_USERS=8
GENERATOR_INTERVAL_SECONDS=1.0

usage() {
  cat <<'EOF'
Uso:
  ./scripts/demo_local.sh              # arranca 5 nodos + generador, espera /status, curls
  ./scripts/demo_local.sh --reset      # borra ./data/node{1..5} y ./data/demo-local; luego start
  ./scripts/demo_local.sh stop         # detiene nodos y generador (PIDs en demo.pid)

Todos los nodos usan --bind-host auto. Mezcla IPv4/IPv6 solo en --peers y curls.
Difficulty común (6) y --pow-workers heterogéneos por nodo (4/1/2/1/2).
Timeout de wait HTTP (9081–9085): 60s.

La demo levanta siempre la billetera en modo --generator para alimentar el mempool.
EOF
}

die() {
  echo "ERROR: $*" >&2
  exit 1
}

port_in_use() {
  local port="$1"
  # Mismo criterio que dual_stack (SO_REUSEADDR): sin eso, proxies localhost de
  # WSL/Cursor dejan falso positivo "puerto ocupado" aunque el nodo sí pueda bindear.
  "$PYTHON" - "$port" <<'PY'
import socket, sys
port = int(sys.argv[1])
for family, addr in ((socket.AF_INET, "127.0.0.1"), (socket.AF_INET6, "::1")):
    s = socket.socket(family, socket.SOCK_STREAM)
    try:
        if family == socket.AF_INET6:
            s.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 1)
        s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        s.bind((addr, port))
    except OSError:
        sys.exit(0)
    finally:
        s.close()
sys.exit(1)
PY
}

check_ports_free() {
  local p
  for p in "${TCP_PORTS[@]}" "${HTTP_PORTS[@]}"; do
    if port_in_use "$p"; then
      die "puerto ${p} ocupado. Liberá el puerto o ejecutá: ./scripts/demo_local.sh stop"
    fi
  done
}

reset_data() {
  local n
  echo "Reset: borrando ./data/node{1..5} y ./data/demo-local ..."
  for n in 1 2 3 4 5; do
    rm -rf "${ROOT}/data/node${n}"
  done
  rm -rf "${DEMO_DIR}"
}

stop_orphan_hashcoin() {
  # Por si el pidfile se borró (p.ej. --reset) y quedaron procesos hashcoin.
  if pgrep -f 'hashcoin.py node start' >/dev/null 2>&1; then
    echo "Deteniendo nodos huérfanos (hashcoin.py node start) ..."
    pkill -TERM -f 'hashcoin.py node start' 2>/dev/null || true
    sleep 0.5
    pkill -KILL -f 'hashcoin.py node start' 2>/dev/null || true
  fi
  if pgrep -f 'hashcoin.py wallet' >/dev/null 2>&1; then
    echo "Deteniendo billetera/generador huérfano ..."
    pkill -TERM -f 'hashcoin.py wallet' 2>/dev/null || true
    sleep 0.3
    pkill -KILL -f 'hashcoin.py wallet' 2>/dev/null || true
  fi
}

stop_nodes() {
  local pid
  if [[ -f "$PIDFILE" ]]; then
    echo "Deteniendo demo (nodos + generador, SIGTERM) ..."
    while read -r pid; do
      [[ -z "${pid}" ]] && continue
      if kill -0 "$pid" 2>/dev/null; then
        kill -TERM "$pid" 2>/dev/null || true
      fi
    done <"$PIDFILE"
    # Espera breve a que bajen
    local i=0
    while read -r pid; do
      [[ -z "${pid}" ]] && continue
      while kill -0 "$pid" 2>/dev/null && (( i < 20 )); do
        sleep 0.25
        i=$((i + 1))
      done
      if kill -0 "$pid" 2>/dev/null; then
        echo "WARNING: PID ${pid} no terminó; enviando SIGKILL" >&2
        kill -KILL "$pid" 2>/dev/null || true
      fi
    done <"$PIDFILE"
    rm -f "$PIDFILE"
    echo "Demo detenida."
  else
    echo "No hay pidfile en ${PIDFILE}."
  fi
  stop_orphan_hashcoin
}

on_signal() {
  echo ""
  echo "Señal recibida; deteniendo demo ..."
  stop_nodes
  exit 130
}

http_ok() {
  local port="$1"
  curl -fsS --max-time 2 "http://127.0.0.1:${port}/status" >/dev/null 2>&1
}

wait_http_ready() {
  local deadline=$((SECONDS + WAIT_TIMEOUT_SECS))
  local pending port
  echo "Esperando HTTP /status en 9081–9085 (timeout ${WAIT_TIMEOUT_SECS}s) ..."
  while (( SECONDS < deadline )); do
    pending=()
    for port in "${HTTP_PORTS[@]}"; do
      if ! http_ok "$port"; then
        pending+=("$port")
      fi
    done
    if ((${#pending[@]} == 0)); then
      echo "Todos los nodos responden HTTP."
      return 0
    fi
    sleep 0.5
  done
  echo "ERROR: timeout ${WAIT_TIMEOUT_SECS}s esperando /status en: ${pending[*]}" >&2
  echo "Logs en ${DEMO_DIR}/nodeN.log" >&2
  stop_nodes
  exit 1
}

start_node() {
  local node_id="$1"
  local tcp="$2"
  local http="$3"
  local peers="$4"
  local workers="$5"
  local log="${DEMO_DIR}/${node_id}.log"

  echo "Arrancando ${node_id} (tcp=${tcp} http=${http} pow-workers=${workers} difficulty=${DIFFICULTY}) ..."
  # Nueva sesión (setsid) + stdin cerrado: el one-shot sale tras el wait y los
  # nodos siguen vivos hasta ./scripts/demo_local.sh stop.
  setsid env PYTHONUNBUFFERED=1 "$PYTHON" hashcoin.py node start \
    --node-id "$node_id" \
    --bind-host auto \
    --tcp-port "$tcp" \
    --http-port "$http" \
    --peers "$peers" \
    --pow-workers "$workers" \
    --block-interval-seconds "$BLOCK_INTERVAL_SECONDS" \
    --difficulty "$DIFFICULTY" \
    --min-tx-per-block "$MIN_TX_PER_BLOCK" \
    --genesis-prefund-accounts "$GENESIS_PREFUND_ACCOUNTS" \
    < /dev/null >"$log" 2>&1 &
  local pid=$!
  echo "$pid" >>"$PIDFILE"
  disown "$pid" 2>/dev/null || true
}

start_wallet_generator() {
  mkdir -p "$WALLET_KEYS_DIR"
  echo "Arrancando billetera generador (users=${GENERATOR_USERS} interval=${GENERATOR_INTERVAL_SECONDS}s) ..."
  setsid env PYTHONUNBUFFERED=1 "$PYTHON" hashcoin.py wallet \
    --node-url "http://127.0.0.1:9081" \
    --fallback-node-url "http://127.0.0.1:9083" \
    --keys-dir "$WALLET_KEYS_DIR" \
    --generator \
    --generator-users "$GENERATOR_USERS" \
    --generator-interval-seconds "$GENERATOR_INTERVAL_SECONDS" \
    < /dev/null >"$WALLET_LOG" 2>&1 &
  local pid=$!
  echo "$pid" >>"$PIDFILE"
  disown "$pid" 2>/dev/null || true
}

start_all() {
  mkdir -p "$DEMO_DIR"
  : >"$PIDFILE"

  # Mapa peers (B-04): misma aridad que compose; mezcla 127.0.0.1 / [::1]
  start_node node1 8001 9081 "127.0.0.1:8002,[::1]:8003" "${NODE_WORKERS[0]}"
  start_node node2 8002 9082 "[::1]:8001,127.0.0.1:8004" "${NODE_WORKERS[1]}"
  start_node node3 8003 9083 "127.0.0.1:8001,[::1]:8004,127.0.0.1:8005" "${NODE_WORKERS[2]}"
  start_node node4 8004 9084 "[::1]:8002,127.0.0.1:8003,[::1]:8005" "${NODE_WORKERS[3]}"
  start_node node5 8005 9085 "[::1]:8003,127.0.0.1:8004" "${NODE_WORKERS[4]}"
}

run_curls() {
  echo ""
  echo "=== Chequeos curl (IPv4 / IPv6) ==="
  echo "--- http://127.0.0.1:9081/status ---"
  curl -sS "http://127.0.0.1:9081/status"
  echo ""
  echo "--- http://[::1]:9081/status ---"
  curl -sS "http://[::1]:9081/status"
  echo ""
  echo "--- http://127.0.0.1:9083/status ---"
  curl -sS "http://127.0.0.1:9083/status"
  echo ""
  echo "--- http://[::1]:9083/status ---"
  curl -sS "http://[::1]:9083/status"
  echo ""
}

print_hints() {
  cat <<EOF

Demo lista (5 nodos + generador). PIDs en ${PIDFILE}.
Logs: ${DEMO_DIR}/nodeN.log y ${WALLET_LOG}.

Parámetros orientativos: difficulty=${DIFFICULTY}, min-tx=${MIN_TX_PER_BLOCK},
interval=${BLOCK_INTERVAL_SECONDS}s, generador cada ${GENERATOR_INTERVAL_SECONDS}s.
PoW paralelo (difficulty común, workers por nodo): node1=${NODE_WORKERS[0]} node2=${NODE_WORKERS[1]} node3=${NODE_WORKERS[2]} node4=${NODE_WORKERS[3]} node5=${NODE_WORKERS[4]}.

Ver el minado paralelo (los logs muestran workers=N y worker_residue=i):
  grep -h "mining:" ${DEMO_DIR}/node*.log

Parar:
  ./scripts/demo_local.sh stop

Seguir el generador:
  tail -f ${WALLET_LOG}
EOF
}

main() {
  local do_reset=0
  local cmd=start

  while [[ $# -gt 0 ]]; do
    case "$1" in
      -h | --help)
        usage
        exit 0
        ;;
      --reset)
        do_reset=1
        shift
        ;;
      stop)
        cmd=stop
        shift
        ;;
      start)
        cmd=start
        shift
        ;;
      *)
        usage >&2
        die "argumento desconocido: $1"
        ;;
    esac
  done

  if [[ "$cmd" == "stop" ]]; then
    stop_nodes
    exit 0
  fi

  if [[ -f "$PIDFILE" ]]; then
    # Si ya hay demo corriendo, no arrancar otra encima
    local alive=0 pid
    while read -r pid; do
      [[ -z "${pid}" ]] && continue
      if kill -0 "$pid" 2>/dev/null; then
        alive=1
        break
      fi
    done <"$PIDFILE"
    if ((alive)); then
      die "demo ya en ejecución (pidfile ${PIDFILE}). Usá: ./scripts/demo_local.sh stop"
    fi
    rm -f "$PIDFILE"
  fi

  if ((do_reset)); then
    stop_nodes || true
    reset_data
  fi

  trap on_signal INT TERM
  check_ports_free
  start_all
  wait_http_ready
  start_wallet_generator
  run_curls
  print_hints
}

main "$@"
