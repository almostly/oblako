"""The IAM gateway: an AWS endpoint that enforces IAM on the credentials STS issues.

``oblako up iam-gateway`` starts it on its port (8019). A client pointed at it with
``AWS_ENDPOINT_URL`` gets STS that checks web identity tokens and trust
policies, and every other service behind a SigV4 and identity-policy check (see
``app``). Containers reach it on ``host.docker.internal``.

    from oblako.engines.iam_gateway import start_in_thread
    url = start_in_thread()
"""

from __future__ import annotations

import threading
import time

from oblako import ports
from oblako.engines import listen
from oblako.engines.identity import claim_port, identify, is_engine

from .app import app, create_app

__all__ = ["app", "create_app", "is_running", "start_in_thread"]

DEFAULT_PORT = ports.IAM_GATEWAY

_servers: dict[int, object] = {}
_lock = threading.Lock()


def is_running(port: int = DEFAULT_PORT, timeout: float = 0.5) -> bool:
    """Return True if the gateway answers on the port."""
    return is_engine(port, "iam_gateway", timeout)


def start_in_thread(port: int = DEFAULT_PORT) -> str:
    """Start the gateway in a daemon thread (idempotent). Returns its URL."""
    import uvicorn

    url = f"http://localhost:{port}"
    if is_running(port):
        return url
    with _lock:
        if port in _servers:
            return url
        claim_port(port, "iam_gateway")
        config = uvicorn.Config(
            identify(create_app(), "iam_gateway"),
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
    raise RuntimeError(f"iam gateway did not start on port {port}")
