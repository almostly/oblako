"""EKS API proxy over moto whose clusters are real Kubernetes clusters on kind.

moto keeps EKS's control-plane records (clusters, node groups, add-ons) but
nothing runs behind them. This proxy forwards every call to moto and adds the
cluster itself (see ``clusters``):

* ``CreateCluster`` starts a kind cluster that signs service-account tokens with
  a new OIDC issuer's key, and answers CREATING;
* ``DescribeCluster`` reports the real state (CREATING, ACTIVE, FAILED), the
  kind API server's endpoint and CA, and the issuer in ``identity.oidc``;
* ``DeleteCluster`` deletes the kind cluster and the issuer's key.

The ``cluster_active`` waiter, ``aws eks describe-cluster`` and IRSA setup
scripts (which read ``identity.oidc.issuer``) work unchanged.

A second app, served over HTTPS, is the pod identity webhook (see ``webhook``).
"""

from __future__ import annotations

import json
import os
import re
import threading

import httpx
from starlette.applications import Starlette
from starlette.concurrency import run_in_threadpool
from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.routing import Route

from oblako import config, ports

from . import clusters, webhook

_CLUSTER_PATH = re.compile(r"^/clusters/([^/]+)/?$")


def _moto_url() -> str:
    """Return the moto endpoint URL."""
    return os.environ.get("OBLAKO_MOTO_ENDPOINT") or f"http://localhost:{ports.MOTO}"


def _region(request: Request) -> str:
    """Return the region the request was signed for (or oblako's)."""
    auth = request.headers.get("authorization", "")
    match = re.search(r"Credential=[^/]+/\d{8}/([^/]+)/", auth)
    return match.group(1) if match else config.region()


def _on_ready(cluster: clusters.Cluster) -> None:
    """Once the kind cluster is up: register the webhook, start the IAM gateway."""
    webhook.register(cluster)
    if os.environ.get("OBLAKO_EKS_START_GATEWAY", "1") != "0":
        from oblako.engines import host

        try:
            host.start("iam-gateway")
        except Exception:
            pass  # already running on its port, or started some other way


async def _forward(request: Request, body: bytes) -> httpx.Response:
    """Send the request to moto and return its answer."""
    headers = {
        k: v
        for k, v in request.headers.items()
        if k.lower() not in ("host", "content-length")
    }
    query = request.url.query
    async with httpx.AsyncClient(timeout=60) as client:
        return await client.request(
            request.method,
            _moto_url() + request.url.path + (f"?{query}" if query else ""),
            content=body,
            headers=headers,
        )


def _json(upstream: httpx.Response, document: dict | None = None) -> Response:
    """Pass moto's answer on, replacing its JSON body if given."""
    if document is None:
        return Response(
            upstream.content,
            status_code=upstream.status_code,
            media_type=upstream.headers.get("content-type"),
        )
    return JSONResponse(document, status_code=upstream.status_code)


async def handle(request: Request) -> Response:
    """Add the real cluster to moto's answers for create, describe and delete."""
    body = await request.body()
    path = request.url.path
    method = request.method
    creating = method == "POST" and path.rstrip("/") == "/clusters"
    base = None
    if creating:  # refuse a bad issuer choice before moto records the cluster
        try:
            request_body = json.loads(body or b"{}")
            tags = request_body.get("tags") if isinstance(request_body, dict) else None
            base = clusters.issuer_base(tags)
        except ValueError as err:
            return JSONResponse(
                {"message": str(err)},
                status_code=400,
                headers={"x-amzn-ErrorType": "InvalidParameterException"},
            )
    upstream = await _forward(request, body)
    if upstream.status_code >= 300:
        return _json(upstream)

    if creating:
        document = upstream.json()
        moto_cluster = document.get("cluster") or {}
        name = moto_cluster.get("name")
        if name:
            cluster = await run_in_threadpool(
                clusters.create, name, _region(request), _on_ready, base
            )
            document["cluster"] = clusters.describe(cluster, moto_cluster)
        return _json(upstream, document)

    match = _CLUSTER_PATH.match(path)
    if match and method == "GET":
        document = upstream.json()
        cluster = clusters.load(match.group(1))
        if cluster is not None:
            document["cluster"] = clusters.describe(
                cluster, document.get("cluster", {})
            )
        return _json(upstream, document)
    if match and method == "DELETE":
        document = upstream.json()
        cluster = clusters.load(match.group(1))
        if cluster is not None:
            threading.Thread(
                target=clusters.delete, args=(cluster.name,), daemon=True
            ).start()
            cluster.status = "DELETING"
            document["cluster"] = clusters.describe(
                cluster, document.get("cluster", {})
            )
        return _json(upstream, document)
    return _json(upstream)


def create_app() -> Starlette:
    """Build the EKS proxy's ASGI app."""
    methods = ["GET", "POST", "PUT", "DELETE", "PATCH"]
    return Starlette(routes=[Route("/{path:path}", handle, methods=methods)])


async def mutate(request: Request) -> Response:
    """Answer an AdmissionReview from a kind cluster's API server."""
    name = request.path_params["cluster"]
    try:
        review = json.loads(await request.body())
    except ValueError:
        return JSONResponse({"error": "not an AdmissionReview"}, status_code=400)
    admission = review.get("request") or {}
    cluster = clusters.load(name)
    if cluster is None:
        result = {"uid": admission.get("uid", ""), "allowed": True}
    else:
        result = await run_in_threadpool(
            webhook.review, cluster, admission, webhook.gateway_url_for_pods()
        )
    return JSONResponse(
        {
            "apiVersion": review.get("apiVersion", "admission.k8s.io/v1"),
            "kind": "AdmissionReview",
            "response": result,
        }
    )


async def issuer_document(request: Request) -> Response:
    """Serve an OIDC issuer's discovery document or JWKS, as EKS's issuer host does."""
    from oblako.engines.iam import oidc

    issuer = oidc.by_id(request.path_params["issuer_id"])
    document = request.path_params["document"]
    if issuer is not None and document == "keys":
        return JSONResponse(issuer.jwks())
    if issuer is not None and document == ".well-known/openid-configuration":
        return JSONResponse(issuer.discovery())
    return JSONResponse({"message": "Not Found"}, status_code=404)


def create_webhook_app() -> Starlette:
    """Build the HTTPS app: the pod identity webhook and the OIDC issuers."""
    return Starlette(
        routes=[
            Route("/mutate/{cluster}", mutate, methods=["POST"]),
            Route(
                "/id/{issuer_id}/{document:path}",
                issuer_document,
                methods=["GET"],
            ),
        ]
    )


app = create_app()
