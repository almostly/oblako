"""EKS whose clusters run on kind, with IRSA (see ``app``, ``clusters``, ``webhook``).

``oblako up eks`` starts the EKS API proxy on 8023, which the ``oblako`` profile's
``eks`` endpoint points at, and the pod identity webhook on 8024 (HTTPS), which
the kind clusters call. Needs kind and kubectl.

    from oblako.engines.eks_control import get_client
    eks = get_client()  # boto3 eks, pointed at the proxy
"""

from __future__ import annotations

import os
import threading
import time

from oblako import ports
from oblako.engines import listen
from oblako.engines.identity import claim_port, identify, is_engine

from .app import app, create_app, create_webhook_app

__all__ = ["app", "create_app", "get_client", "is_running", "start_in_thread"]

DEFAULT_PORT = ports.EKS_CONTROL

_servers: dict[int, object] = {}
_lock = threading.Lock()


def is_running(port: int = DEFAULT_PORT, timeout: float = 0.5) -> bool:
    """Return True if the EKS proxy answers on the port."""
    return is_engine(port, "eks_control", timeout)


def _serve(app, port: int, name: str, **tls) -> None:
    """Start one uvicorn server in a daemon thread."""
    import uvicorn

    claim_port(port, name)
    server = uvicorn.Server(
        uvicorn.Config(identify(app, name), port=port, log_level="warning", **tls)
    )
    threading.Thread(
        target=server.run, kwargs={"sockets": listen.sockets(port)}, daemon=True
    ).start()
    _servers[port] = server


def _reregister() -> None:
    """Register the webhook again in every active cluster, and rebind access policies.

    Its certificate may have been issued again since (a new host address), and a
    cluster made by an older oblako may name another URL for it. Namespace-scoped
    access policies are bound in namespaces created since.
    """
    from . import access, clusters, webhook

    for cluster in clusters.all_clusters():
        if cluster.status != "ACTIVE":
            continue
        try:
            webhook.register(cluster)
            access.sync_bindings(cluster)
        except Exception:
            pass  # the kind cluster is gone or stopped: nothing to update


def start_in_thread(port: int = DEFAULT_PORT, webhook_port: int | None = None) -> str:
    """Start the EKS proxy and the pod identity webhook (idempotent). Returns the URL."""
    from . import webhook

    url = f"http://localhost:{port}"
    if is_running(port):
        return url
    webhook_port = webhook_port or ports.EKS_WEBHOOK
    with _lock:
        if port in _servers:
            return url
        cert, key, _ = webhook.ensure_tls()
        _serve(
            create_webhook_app(),
            webhook_port,
            "eks_webhook",
            ssl_certfile=str(cert),
            ssl_keyfile=str(key),
        )
        _serve(create_app(), port, "eks_control")
        threading.Thread(target=_reregister, daemon=True).start()
        if os.environ.get("OBLAKO_EKS_NODES", "1") != "0":
            from . import nodes

            nodes.start()  # EC2 instances tagged for a cluster join it as nodes
    deadline = time.time() + 10
    while time.time() < deadline:
        if is_running(port):
            return url
        time.sleep(0.1)
    raise RuntimeError(f"eks proxy did not start on port {port}")


def get_client(port: int = DEFAULT_PORT):
    """Return a boto3 ``eks`` client wired to the proxy."""
    import os

    import boto3

    start_in_thread(port)
    return boto3.client(
        "eks",
        endpoint_url=f"http://localhost:{port}",
        region_name=os.environ.get("AWS_DEFAULT_REGION", "us-east-1"),
        aws_access_key_id=os.environ.get("AWS_ACCESS_KEY_ID", "test"),
        aws_secret_access_key=os.environ.get("AWS_SECRET_ACCESS_KEY", "test"),
    )
