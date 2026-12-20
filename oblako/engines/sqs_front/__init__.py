"""SQS with AWS's validation, in front of moto's queues (see ``app``).

``oblako up moto`` starts it on its port (8025), and the oblako profile's SQS
endpoint points here. Containers reach it on ``host.docker.internal``.

    from oblako.engines.sqs_front import start_in_thread
    url = start_in_thread()
"""

from __future__ import annotations

import threading
import time

from oblako import ports
from oblako.engines import listen
from oblako.engines.identity import claim_port, identify, is_engine

from .app import Refusal, create_app

__all__ = ["Refusal", "create_app", "is_running", "start_in_thread"]

DEFAULT_PORT = ports.SQS

_servers: dict[int, object] = {}
_lock = threading.Lock()


def is_running(port: int = DEFAULT_PORT, timeout: float = 0.5) -> bool:
    """Return True if the front answers on the port."""
    return is_engine(port, "sqs_front", timeout)


def start_in_thread(port: int = DEFAULT_PORT, backend_url: str | None = None) -> str:
    """Start the front in a daemon thread (idempotent). Returns its URL."""
    import uvicorn

    url = f"http://localhost:{port}"
    if is_running(port):
        return url
    with _lock:
        if port in _servers:
            return url
        claim_port(port, "sqs_front")
        config = uvicorn.Config(
            identify(create_app(backend_url), "sqs_front"),
            port=port,
            log_level="warning",
        )
        server = uvicorn.Server(config)
        # loopback plus the address containers reach the host on (see listen)
        threading.Thread(
            target=server.run, kwargs={"sockets": listen.sockets(port)}, daemon=True
        ).start()
        _servers[port] = server
    deadline = time.time() + 10
    while time.time() < deadline:
        if is_running(port):
            return url
        time.sleep(0.1)
    raise RuntimeError(f"the SQS front did not start on port {port}")
