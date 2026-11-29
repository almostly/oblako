"""Open the sockets a host engine listens on: this machine and its containers only.

Engines that containers call (Trino calls the Glue catalog, nginx calls the S3
extensions, Step Functions calls the Lambda shim) used to listen on every
interface, so other machines on the network could call them too. They now listen
where the container services publish their ports (see
:func:`oblako.services.backends.bind_addresses`): loopback, plus the docker
bridge's gateway on engines other than Docker Desktop, which routes
``host.docker.internal`` to loopback itself. ``::1`` is added next to
``127.0.0.1`` because macOS resolves ``*.localhost`` names to it.
"""

from __future__ import annotations

import os
import socket


def addresses() -> list[str]:
    """Return the addresses host engines listen on; ``OBLAKO_BIND_ADDRESS`` overrides them."""
    chosen = os.environ.get("OBLAKO_BIND_ADDRESS")
    if chosen:
        found = [a.strip() for a in chosen.split(",") if a.strip()]
    else:
        found = ["127.0.0.1"]
        try:
            import docker

            from oblako.services.backends import bind_addresses

            found = bind_addresses(docker.from_env())
        except Exception:
            pass  # no docker: no containers to reach the engine, so loopback is enough
    if "127.0.0.1" in found:
        found = [*found, "::1"]
    return list(dict.fromkeys(found))


def sockets(port: int) -> list[socket.socket]:
    """Bind ``port`` on every address in :func:`addresses`, ready for uvicorn."""
    bound: list[socket.socket] = []
    for address in addresses():
        family = socket.AF_INET6 if ":" in address else socket.AF_INET
        sock = socket.socket(family, socket.SOCK_STREAM)
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        if family == socket.AF_INET6:
            sock.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 1)
        try:
            sock.bind((address, port))
        except OSError:
            sock.close()
            if address == "::1":
                continue  # a machine without IPv6 loopback still serves 127.0.0.1
            for other in bound:
                other.close()
            raise
        bound.append(sock)
    return bound
