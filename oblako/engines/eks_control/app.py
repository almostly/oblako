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

from . import access, authenticator, clusters, nodes, webhook

_CLUSTER_PATH = re.compile(r"^/clusters/([^/]+)/?$")
# node-group calls after which the group's instances are brought to its size
_NODEGROUP_PATH = re.compile(
    r"^/clusters/([^/]+)/node-groups(?:/([^/]+)(/update-config)?)?/?$"
)


def _moto_url() -> str:
    """Return the moto endpoint URL."""
    return os.environ.get("OBLAKO_MOTO_ENDPOINT") or f"http://localhost:{ports.MOTO}"


def _region(request: Request) -> str:
    """Return the region the request was signed for (or oblako's)."""
    auth = request.headers.get("authorization", "")
    match = re.search(r"Credential=[^/]+/\d{8}/([^/]+)/", auth)
    return match.group(1) if match else config.region()


def _access_key(request: Request) -> str:
    """Return the access key id a request was signed with (empty if unsigned)."""
    match = re.search(r"Credential=([^/]+)/", request.headers.get("authorization", ""))
    return match.group(1) if match else ""


def _error(err: access.AccessError) -> JSONResponse:
    """Return an EKS (rest-json) error response."""
    return JSONResponse(
        {"message": err.message},
        status_code=err.status,
        headers={"x-amzn-ErrorType": err.code},
    )


# (method, path pattern) -> access-entry operation; principal and policy ARNs come
# URL-encoded, one path segment each
_ACCESS_ROUTES = [
    ("GET", ("access-policies",), "ListAccessPolicies"),
    ("POST", ("clusters", "*", "access-entries"), "CreateAccessEntry"),
    ("GET", ("clusters", "*", "access-entries"), "ListAccessEntries"),
    ("GET", ("clusters", "*", "access-entries", "*"), "DescribeAccessEntry"),
    ("POST", ("clusters", "*", "access-entries", "*"), "UpdateAccessEntry"),
    ("DELETE", ("clusters", "*", "access-entries", "*"), "DeleteAccessEntry"),
    (
        "POST",
        ("clusters", "*", "access-entries", "*", "access-policies"),
        "AssociateAccessPolicy",
    ),
    (
        "GET",
        ("clusters", "*", "access-entries", "*", "access-policies"),
        "ListAssociatedAccessPolicies",
    ),
    (
        "DELETE",
        ("clusters", "*", "access-entries", "*", "access-policies", "*"),
        "DisassociateAccessPolicy",
    ),
]


def _access_route(method: str, raw_path: str) -> tuple[str, list[str]] | None:
    """Return (operation, decoded wildcard segments) for an access-entry call."""
    from urllib.parse import unquote

    segments = [unquote(part) for part in raw_path.strip("/").split("/")]
    for want_method, pattern, operation in _ACCESS_ROUTES:
        if want_method != method or len(pattern) != len(segments):
            continue
        if all(p == "*" or p == s for p, s in zip(pattern, segments)):
            return operation, [s for p, s in zip(pattern, segments) if p == "*"]
    return None


async def _access_call(request: Request, body: bytes, route) -> Response:
    """Answer an access-entry operation from oblako's store."""
    operation, values = route
    try:
        params = json.loads(body) if body else {}
    except ValueError:
        params = {}
    if not isinstance(params, dict):
        params = {}
    params.update(dict(request.query_params))
    cluster_name = values[0] if values else None
    if len(values) > 1:
        params["principalArn"] = values[1]
    if len(values) > 2:
        params["policyArn"] = values[2]
    try:
        result = await run_in_threadpool(access.call, operation, cluster_name, params)
    except access.AccessError as err:
        return _error(err)
    return JSONResponse(result)


def _on_ready(cluster: clusters.Cluster) -> None:
    """Once the kind cluster is up: register the webhook, bind access policies, and
    start the IAM gateway."""
    webhook.register(cluster)
    access.sync_bindings(cluster)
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
    raw_path = request.scope.get("raw_path", path.encode()).decode().split("?")[0]
    route = _access_route(method, raw_path)
    if route is not None:  # moto has no access entries: oblako keeps them
        return await _access_call(request, body, route)
    try:
        request_body = json.loads(body or b"{}")
    except ValueError:
        request_body = {}
    if not isinstance(request_body, dict):
        request_body = {}
    update = re.match(r"^/clusters/([^/]+)/update-config/?$", path)
    if method == "POST" and update and request_body.get("accessConfig"):
        try:
            result = await run_in_threadpool(
                access.update_mode, update.group(1), request_body["accessConfig"]
            )
        except access.AccessError as err:
            return _error(err)
        return JSONResponse(result)
    creating = method == "POST" and path.rstrip("/") == "/clusters"
    base = None
    if creating:  # refuse a bad issuer or access choice before moto records the cluster
        try:
            base = clusters.issuer_base(request_body.get("tags"))
        except ValueError as err:
            return JSONResponse(
                {"message": str(err)},
                status_code=400,
                headers={"x-amzn-ErrorType": "InvalidParameterException"},
            )
        mode = (request_body.get("accessConfig") or {}).get("authenticationMode")
        if mode and mode not in access.MODES:
            return _error(
                access.AccessError(
                    "InvalidParameterException",
                    f"authenticationMode must be one of {', '.join(access.MODES)}",
                )
            )
    upstream = await _forward(request, body)
    if upstream.status_code >= 300:
        return _json(upstream)

    if creating:
        document = upstream.json()
        moto_cluster = document.get("cluster") or {}
        name = moto_cluster.get("name")
        if name:
            creator = authenticator.caller_of_key(_access_key(request))
            cluster = await run_in_threadpool(
                _create, name, _region(request), base, request_body, creator
            )
            document["cluster"] = _describe(cluster, moto_cluster)
        return _json(upstream, document)

    group = _NODEGROUP_PATH.match(path)
    if group and method in ("POST", "DELETE"):
        _scale_later(group, method, upstream)
        return _json(upstream)

    match = _CLUSTER_PATH.match(path)
    if match and method == "GET":
        document = upstream.json()
        cluster = clusters.load(match.group(1))
        if cluster is not None:
            document["cluster"] = _describe(cluster, document.get("cluster", {}))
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


def _scale_later(group: re.Match, method: str, upstream: httpx.Response) -> None:
    """After moto records a node-group change, launch or end its instances."""
    cluster = clusters.load(group.group(1))
    if cluster is None:
        return
    name = group.group(2)
    if name is None:  # CreateNodegroup: the name is in moto's answer
        name = (upstream.json().get("nodegroup") or {}).get("nodegroupName")
    elif not group.group(3) and method != "DELETE":
        return
    if name:
        threading.Thread(
            target=nodes.scale_nodegroup,
            args=(cluster, name, method == "DELETE"),
            daemon=True,
        ).start()


def _create(name, region, base, request_body, creator) -> clusters.Cluster:
    """Start a cluster and record who may sign in to it."""
    cluster = clusters.create(name, region, _on_ready, base)
    if not (cluster.directory / "access.json").exists():
        access.configure(cluster, request_body.get("accessConfig"), creator)
    return cluster


def _describe(cluster: clusters.Cluster, moto_cluster: dict) -> dict:
    """Return DescribeCluster's cluster, with the real cluster and its accessConfig."""
    out = clusters.describe(cluster, moto_cluster)
    out["accessConfig"] = access.access_config_response(access.load(cluster))
    return out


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


async def authenticate(request: Request) -> Response:
    """Answer a TokenReview from a kind cluster's API server (kubectl's IAM sign-in)."""
    name = request.path_params["cluster"]
    try:
        review = json.loads(await request.body())
    except ValueError:
        return JSONResponse({"error": "not a TokenReview"}, status_code=400)
    token = ((review.get("spec") or {}).get("token")) or ""
    status: dict = {"authenticated": False}
    cluster = clusters.load(name)
    if cluster is not None and token.startswith(authenticator.PREFIX):
        try:
            caller = await run_in_threadpool(authenticator.verify, token, name)
            found = await run_in_threadpool(
                access.identity, cluster, caller.arn, caller.account
            )
        except authenticator.TokenRejected as err:
            status["error"] = str(err)
            found = None
        if found is not None:
            status = {
                "authenticated": True,
                "user": {
                    "username": found["username"],
                    "uid": f"aws-iam-authenticator:{caller.account}:{caller.user_id}",
                    "groups": found["groups"],
                    "extra": {
                        "arn": [caller.arn],
                        "canonicalArn": [access.principal_key(caller.arn)],
                        "accountId": [caller.account],
                    },
                },
            }
        elif "error" not in status:
            status["error"] = "the IAM identity has no access to this cluster"
    return JSONResponse(
        {
            "apiVersion": review.get("apiVersion", "authentication.k8s.io/v1"),
            "kind": "TokenReview",
            "status": status,
        }
    )


def create_webhook_app() -> Starlette:
    """Build the HTTPS app: the pod identity webhook, the token authenticator and
    the OIDC issuers."""
    return Starlette(
        routes=[
            Route("/mutate/{cluster}", mutate, methods=["POST"]),
            Route("/authenticate/{cluster}", authenticate, methods=["POST"]),
            Route(
                "/id/{issuer_id}/{document:path}",
                issuer_document,
                methods=["GET"],
            ),
        ]
    )


app = create_app()
