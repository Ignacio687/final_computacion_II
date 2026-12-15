"""Servidores y clientes TCP/HTTP con escucha IPv4/IPv6 nativa (sockets dedicados)."""

from __future__ import annotations

import asyncio
import errno
import socket
from typing import Any, Callable, Coroutine, Sequence

from main.infrastructure.logging.node_logger import get_logger
from main.infrastructure.net.endpoints import format_host_port, resolve_bind_host, strip_host_brackets

ClientConnectedCb = Callable[
    [asyncio.StreamReader, asyncio.StreamWriter],
    Coroutine[Any, Any, None],
]

logger = get_logger("net")

# gaierror codes that mean "no usable IPv6 address for this family" (platform-dependent).
_GAI_FAMILY_UNAVAILABLE: frozenset[int] = frozenset(
    code
    for name in ("EAI_ADDRFAMILY", "EAI_FAMILY", "EAI_NONAME", "EAI_NODATA")
    if (code := getattr(socket, name, None)) is not None
)

# Bind/create OSError errno values that mean the IPv6 family/address is unusable.
_IPV6_FAMILY_UNAVAILABLE_ERRNOS: frozenset[int] = frozenset(
    {
        errno.EAFNOSUPPORT,
        errno.EPROTONOSUPPORT,
        errno.EADDRNOTAVAIL,
    }
)


class StreamServerBundle:
    """Agrupa uno o más ``asyncio.Server`` (p.ej. IPv4 + IPv6 en ``auto``)."""

    def __init__(self, servers: Sequence[asyncio.Server]) -> None:
        if not servers:
            raise ValueError("StreamServerBundle requiere al menos un server")
        self._servers = list(servers)

    @property
    def sockets(self) -> list[socket.socket]:
        result: list[socket.socket] = []
        for server in self._servers:
            if server.sockets:
                result.extend(server.sockets)
        return result

    def close(self) -> None:
        for server in self._servers:
            server.close()

    async def wait_closed(self) -> None:
        for server in self._servers:
            await server.wait_closed()


async def start_stream_server(
    client_connected_cb: ClientConnectedCb,
    bind_host: str,
    port: int,
) -> StreamServerBundle:
    """Levanta servidor(es); ``bind_host=auto`` usa sockets IPv4+IPv6 nativos dedicados."""
    resolved = resolve_bind_host(bind_host)
    if resolved is None:
        return await _start_native_auto_servers(client_connected_cb, port)
    server = await asyncio.start_server(client_connected_cb, host=resolved, port=port)
    return StreamServerBundle([server])


def _make_listening_socket(
    family: int,
    address: tuple[Any, ...],
    *,
    v6only: bool | None = None,
) -> socket.socket:
    sock = socket.socket(family, socket.SOCK_STREAM)
    try:
        if family == socket.AF_INET6 and v6only is not None:
            sock.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 1 if v6only else 0)
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        sock.setblocking(False)
        sock.bind(address)
        sock.listen()
    except OSError:
        sock.close()
        raise
    return sock


def _is_ipv6_family_unavailable(exc: OSError) -> bool:
    """True solo si el errno indica familia/dirección IPv6 inutilizable (no EADDRINUSE/etc.)."""
    return exc.errno is not None and exc.errno in _IPV6_FAMILY_UNAVAILABLE_ERRNOS


async def _ipv6_preflight_usable(loop: asyncio.AbstractEventLoop) -> bool:
    """Preflight pasivo AF_INET6 sin AI_ADDRCONFIG; True si hay sockaddr IPv6 usable."""
    if not socket.has_ipv6:
        return False
    try:
        results = await loop.getaddrinfo(
            None,
            0,
            family=socket.AF_INET6,
            type=socket.SOCK_STREAM,
            proto=socket.IPPROTO_TCP,
            flags=socket.AI_PASSIVE,
        )
    except socket.gaierror as exc:
        if exc.errno in _GAI_FAMILY_UNAVAILABLE:
            return False
        raise
    return any(entry[0] == socket.AF_INET6 for entry in results)


async def _close_servers(servers: Sequence[asyncio.Server]) -> None:
    for server in servers:
        server.close()
        await server.wait_closed()


async def _start_native_auto_servers(
    client_connected_cb: ClientConnectedCb,
    port: int,
) -> StreamServerBundle:
    """Binds AF_INET + AF_INET6(V6ONLY=1); degrada a IPv4 solo si no hay IPv6 usable."""
    v4_sock = _make_listening_socket(socket.AF_INET, ("0.0.0.0", port))
    effective_port = v4_sock.getsockname()[1]

    servers: list[asyncio.Server] = [
        await asyncio.start_server(client_connected_cb, sock=v4_sock)
    ]

    loop = asyncio.get_running_loop()
    try:
        ipv6_usable = await _ipv6_preflight_usable(loop)
    except socket.gaierror:
        await _close_servers(servers)
        raise

    if not ipv6_usable:
        logger.warning(
            "net: IPv6 no disponible al bindear :::%s; se continúa solo con IPv4 (0.0.0.0)",
            effective_port,
        )
        return StreamServerBundle(servers)

    try:
        v6_sock = _make_listening_socket(
            socket.AF_INET6,
            ("::", effective_port),
            v6only=True,
        )
    except OSError as exc:
        if _is_ipv6_family_unavailable(exc):
            logger.warning(
                "net: IPv6 no disponible al bindear :::%s; se continúa solo con IPv4 (0.0.0.0)",
                effective_port,
            )
            return StreamServerBundle(servers)
        await _close_servers(servers)
        raise

    servers.append(await asyncio.start_server(client_connected_cb, sock=v6_sock))
    return StreamServerBundle(servers)


async def open_tcp_connection(host: str, port: int) -> tuple[asyncio.StreamReader, asyncio.StreamWriter]:
    """Conexión saliente; resuelve hostname/IPv4/IPv6 vía ``getaddrinfo``."""
    return await asyncio.open_connection(strip_host_brackets(host), port)


def listen_label(bind_host: str, port: int) -> str:
    """Label pretendido según ``bind_host`` (sin inspeccionar sockets reales)."""
    resolved = resolve_bind_host(bind_host)
    if resolved is None:
        return f"0.0.0.0+[::]:{port} (nativo)"
    return format_host_port(resolved, port)


def listen_label_from_sockets(sockets: Sequence[socket.socket], port: int) -> str:
    """Label según familias realmente abiertas (útil tras degradación IPv6)."""
    has_v4 = any(s.family == socket.AF_INET for s in sockets)
    has_v6 = any(s.family == socket.AF_INET6 for s in sockets)
    if has_v4 and has_v6:
        return f"0.0.0.0+[::]:{port} (nativo)"
    if has_v4:
        return f"0.0.0.0:{port}"
    if has_v6:
        return f"[::]:{port}"
    return f"?:{port}"
