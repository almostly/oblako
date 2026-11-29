"""Open the sockets a host engine listens on: this machine and its containers only.

Engines that containers call (Trino calls the Glue catalog, nginx calls the S3
extensions, Step Functions calls the Lambda shim) used to listen on every
interface, so other machines on the network could call them too. They now listen
where the container services publish their ports (see
:func:`oblako.services.backends.bind_addresses`): loopback, plus the docker
bridge's gateway on engines other than Docker Desktop, which routes
``host.docker.internal`` to loopback itself. Apple's ``container`` reaches the
host on its vmnet gateway instead. ``::1`` is added next to ``127.0.0.1`` because
macOS resolves ``*.localhost`` names to it.
"""

from __future__ import annotations

import os
import socket

from starlette.types import ASGIApp

LOOPBACK = "127.0.0.1"
WILDCARDS = frozenset({"0.0.0.0", "::"})
DOCKER_TIMEOUT = 3  # seconds; a stalled engine API falls back to loopback


def _discovered() -> list[str]:
    """Return loopback plus the address the configured container engine reaches the host on."""
    from oblako.services import backends

    choice = (os.environ.get("OBLAKO_CONTAINER_BACKEND") or "docker").lower()
    if choice in ("apple", "container"):
        return [LOOPBACK, backends.AppleContainerBackend.HOST_GATEWAY]
    try:
        return backends.bind_addresses(backends.docker_client(timeout=DOCKER_TIMEOUT))
    except Exception:
        return [LOOPBACK]  # no engine: no containers to reach the server


def addresses() -> tuple[list[str], set[str]]:
    """Return the addresses to listen on, and those it may skip when they can't be bound.

    ``OBLAKO_BIND_ADDRESS`` (one address or a comma-separated list) replaces the
    discovered addresses; loopback is kept, since oblako calls its engines on
    ``localhost``.
    """
    chosen = os.environ.get("OBLAKO_BIND_ADDRESS")
    if chosen is not None:
        found = [a.strip() for a in chosen.split(",") if a.strip()]
        if not found:
            raise ValueError(f"OBLAKO_BIND_ADDRESS={chosen!r} names no address")
        optional: set[str] = set()
    else:
        found = _discovered()
        optional = set(found) - {LOOPBACK}  # a gateway that isn't up yet
    if not WILDCARDS & set(found):
        found = [LOOPBACK, *found, "::1"]
        optional.add("::1")  # a machine without IPv6 loopback still serves 127.0.0.1
    return list(dict.fromkeys(found)), optional


def _bind(address: str, port: int) -> socket.socket:
    """Return a listening socket on ``address`` and ``port``."""
    family = socket.AF_INET6 if ":" in address else socket.AF_INET
    sock = socket.socket(family, socket.SOCK_STREAM)
    try:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        if family == socket.AF_INET6:
            sock.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 1)
        sock.bind((address, port))
        sock.listen()
    except OSError:
        sock.close()
        raise
    return sock


def sockets(port: int) -> list[socket.socket]:
    """Listen on ``port`` at every address in :func:`addresses`, ready for uvicorn."""
    wanted, optional = addresses()
    bound: list[socket.socket] = []
    for address in wanted:
        try:
            bound.append(_bind(address, port))
        except OSError:
            if address in optional:
                continue
            for sock in bound:
                sock.close()
            raise
    return bound


def serve(app: ASGIApp, port: int) -> None:
    """Serve an ASGI app on ``port`` at :func:`addresses` until interrupted (blocks)."""
    import uvicorn

    uvicorn.Server(uvicorn.Config(app, port=port)).run(sockets=sockets(port))
