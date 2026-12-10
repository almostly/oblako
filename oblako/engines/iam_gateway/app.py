"""The IAM gateway: one AWS endpoint that checks who calls and what they may do.

oblako's own endpoints accept any keys and allow every call. The gateway sits in
front of them for code that should be held to IAM, such as a pod using IRSA. For
each request it:

1. Lets ``AssumeRoleWithWebIdentity`` through unsigned (as AWS does), and refuses
   any other unsigned request.
2. Finds the secret for the access key: a role session oblako's STS issued, or
   the ``oblako`` profile's own keys, which act as the account's root user. Any
   other key is refused (``InvalidClientTokenId``).
3. Checks the SigV4 signature, and the session token for temporary credentials.
4. Answers STS itself (``AssumeRole``, ``AssumeRoleWithWebIdentity``,
   ``GetCallerIdentity``), so the credentials it mints are ones it knows.
5. For a role session, names the IAM actions and resources the call needs and
   evaluates the role's policies (managed and inline, from moto). An explicit or
   implicit deny returns AWS's ``AccessDenied`` for that service's protocol.
6. Forwards an allowed call unchanged to oblako's endpoint for the service (the
   one ``oblako configure`` writes), and streams the answer back.

Point a client at it with ``AWS_ENDPOINT_URL=http://localhost:8019`` (every
service on one endpoint, routed by the service in the signature).
"""

from __future__ import annotations

import os
import sys
import time
from typing import Iterable
from urllib.parse import parse_qsl

import httpx
from starlette.applications import Starlette
from starlette.background import BackgroundTask
from starlette.concurrency import run_in_threadpool
from starlette.requests import Request
from starlette.responses import JSONResponse, Response, StreamingResponse
from starlette.routing import Route

from oblako import config, ports
from oblako.engines.iam import evaluator, oidc, policies, sessions

from . import authz, operations, sigv4, sts

_HOP_BY_HOP = {
    "host",
    "connection",
    "keep-alive",
    "proxy-connection",
    "transfer-encoding",
    "upgrade",
    "te",
    "trailer",
    "content-length",
}
POLICY_CACHE_SECONDS = 2.0  # policy edits show up within this time


# -----------------------------------------------------------------------------------------------
# Backends
# -----------------------------------------------------------------------------------------------


def _moto_url() -> str:
    """Return the moto endpoint (IAM state, and the default backend)."""
    return os.environ.get("OBLAKO_MOTO_ENDPOINT") or f"http://localhost:{ports.MOTO}"


def backend_for(service_id: str) -> str:
    """Return oblako's endpoint for a service, by its botocore service id."""
    from oblako.notebook import ENDPOINTS

    key = "AWS_ENDPOINT_URL_" + service_id.upper().replace(" ", "_").replace("-", "_")
    return (ENDPOINTS.get(key) or _moto_url()).rstrip("/")


def _admin_client(service: str):
    """Return a boto3 client straight to moto, for IAM state and lookups."""
    import boto3

    return boto3.client(
        service,
        endpoint_url=_moto_url(),
        region_name=config.region(),
        aws_access_key_id="oblako-gateway",
        aws_secret_access_key="oblako-gateway",
    )


def admin_keys() -> tuple[str, str] | None:
    """Return the ``oblako`` profile's key pair: the account's root user here."""
    from oblako.profile import _existing_keys, credentials_path

    return _existing_keys(credentials_path(), "oblako")


# -----------------------------------------------------------------------------------------------
# Policies and lookups
# -----------------------------------------------------------------------------------------------

_policy_cache: dict[str, tuple[float, list]] = {}


def role_statements(role_arn: str) -> list:
    """Return a role's identity-policy statements (cached for a moment)."""
    now = time.monotonic()
    cached = _policy_cache.get(role_arn)
    if cached and now - cached[0] < POLICY_CACHE_SECONDS:
        return cached[1]
    try:
        statements = policies.gather_statements(_admin_client("iam"), role_arn)
    except Exception:
        statements = []  # a deleted role grants nothing
    _policy_cache[role_arn] = (now, statements)
    return statements


def resolve(kind: str, value: str) -> str | None:
    """Look an ARN up in moto: a secret's full ARN, a KMS key's, a role's."""
    try:
        if kind == "secret":
            return _admin_client("secretsmanager").describe_secret(SecretId=value)[
                "ARN"
            ]
        if kind == "kms-key":
            return _admin_client("kms").describe_key(KeyId=value)["KeyMetadata"]["Arn"]
        if kind == "role":
            return _admin_client("iam").get_role(RoleName=value)["Role"]["Arn"]
    except Exception:
        return None
    return None


# -----------------------------------------------------------------------------------------------
# Errors, in each protocol's shape
# -----------------------------------------------------------------------------------------------


def _cbor_text(text: str) -> bytes:
    """Encode a CBOR text string."""
    data = text.encode()
    n = len(data)
    if n < 24:
        head = bytes([0x60 | n])
    elif n < 256:
        head = bytes([0x78, n])
    elif n < 65536:
        head = bytes([0x79]) + n.to_bytes(2, "big")
    else:
        head = bytes([0x7A]) + n.to_bytes(4, "big")
    return head + data


def error(
    protocol: str, code: str, message: str, status: int = 403, json_status: int = 400
) -> Response:
    """Return an AWS error response for a protocol (rest-xml, json, query ...)."""
    if protocol == "rest-xml":
        body = (
            "<?xml version='1.0' encoding='UTF-8'?>"
            f"<Error><Code>{code}</Code><Message>{_xml(message)}</Message>"
            "<RequestId>oblako</RequestId></Error>"
        )
        return Response(body, status, media_type="application/xml")
    if protocol in ("json", "rest-json"):
        return JSONResponse(
            {"__type": code, "message": message, "Message": message},
            status_code=json_status if protocol == "json" else status,
            headers={"x-amzn-ErrorType": code},
            media_type="application/x-amz-json-1.1",
        )
    if protocol == "ec2":
        body = (
            f"<Response><Errors><Error><Code>{code}</Code>"
            f"<Message>{_xml(message)}</Message></Error></Errors>"
            "<RequestID>oblako</RequestID></Response>"
        )
        return Response(body, status, media_type="text/xml")
    if protocol == "smithy-rpc-v2-cbor":
        body = (
            bytes([0xA2])
            + _cbor_text("__type")
            + _cbor_text(code)
            + _cbor_text("message")
            + _cbor_text(message)
        )
        return Response(
            body,
            status,
            media_type="application/cbor",
            headers={"smithy-protocol": "rpc-v2-cbor"},
        )
    return Response(sts.error_xml(code, message), status, media_type="text/xml")


def _xml(text: str) -> str:
    """Escape text for XML."""
    from xml.sax.saxutils import escape

    return escape(text)


def _guess_protocol(headers: dict, signing: str | None) -> str:
    """Guess the protocol of a request no operation was found for."""
    if signing == "s3":
        return "rest-xml"
    if headers.get("x-amz-target"):
        return "json"
    return "query"


def _protocol(op: operations.Operation) -> str:
    """Return an operation's wire protocol."""
    return operations._model(op.service).metadata.get("protocol", "query")


def _denied_message(caller_arn: str, action: str, resource: str, decision: str) -> str:
    """Return AWS's AccessDenied message for an identity-policy decision."""
    why = (
        "with an explicit deny in an identity-based policy"
        if decision == evaluator.DENY
        else f"because no identity-based policy allows the {action} action"
    )
    return (
        f"User: {caller_arn} is not authorized to perform: {action} on resource: "
        f"{resource} {why}"
    )


# -----------------------------------------------------------------------------------------------
# The request pipeline
# -----------------------------------------------------------------------------------------------


def _headers(request: Request) -> dict[str, list[str]]:
    """Return the request headers as lower-case name -> values."""
    found: dict[str, list[str]] = {}
    for key, value in request.headers.items():
        found.setdefault(key.lower(), []).append(value)
    return found


def _form(headers: dict, body: bytes, raw_query: str) -> dict:
    """Return the query and form parameters together (form wins)."""
    params = dict(parse_qsl(raw_query, keep_blank_values=True))
    content_type = (headers.get("content-type") or [""])[0]
    if "x-www-form-urlencoded" in content_type and body:
        params.update(parse_qsl(body.decode(errors="replace"), keep_blank_values=True))
    return params


def _xml_response(text: str) -> Response:
    """Return an STS XML answer."""
    return Response(text, 200, media_type="text/xml")


async def _sts_call(name: str, call, *args) -> Response:
    """Run an STS handler in a thread and turn its errors into STS's."""
    try:
        return _xml_response(await run_in_threadpool(call, *args))
    except sts.StsError as err:
        # the client only sees the code; the log says why, as CloudTrail would
        print(
            f"oblako iam_gateway: {name} refused: {err.code}: {err.message}",
            file=sys.stderr,
            flush=True,
        )
        return Response(
            sts.error_xml(err.code, err.message), err.status, media_type="text/xml"
        )


def _oidc_document(path: str) -> Response | None:
    """Serve an issuer's discovery document or JWKS at ``/id/<ID>/...``, or None."""
    parts = path.strip("/").split("/")
    if len(parts) < 3 or parts[0] != "id":
        return None
    match = oidc.by_id(parts[1])
    if match is None:
        return None
    tail = "/".join(parts[2:])
    if tail == ".well-known/openid-configuration":
        return JSONResponse(match.discovery())
    if tail == "keys":
        return JSONResponse(match.jwks())
    return None


async def handle(request: Request) -> Response:
    """Authenticate, authorize and forward one AWS API request."""
    raw_path = request.scope.get("raw_path", request.url.path.encode()).decode()
    raw_path = raw_path.split("?", 1)[0] or "/"
    raw_query = request.scope.get("query_string", b"").decode()
    headers = _headers(request)
    body = await request.body()

    try:
        cred = sigv4.parse(headers, raw_query)
    except sigv4.SignatureError as err:
        return error(_guess_protocol(headers, None), err.code, err.message)

    if cred is None:
        params = _form(headers, body, raw_query)
        if params.get("Action") == "AssumeRoleWithWebIdentity":
            iam = _admin_client("iam")
            return await _sts_call(
                "AssumeRoleWithWebIdentity",
                sts.assume_role_with_web_identity,
                iam,
                params,
            )
        if request.method == "GET":
            document = _oidc_document(raw_path)
            if document is not None:
                return document
        return error(
            _guess_protocol(headers, None),
            "MissingAuthenticationToken",
            "Request is missing Authentication Token",
        )

    # who signed it
    admin = admin_keys()
    session = None
    if admin and cred.access_key_id == admin[0]:
        secret = admin[1]
        account = config.account_id()
        caller = sts.Caller(f"arn:aws:iam::{account}:root", account, account)
    else:
        session = sessions.lookup(cred.access_key_id)
        if session is None:
            protocol = _guess_protocol(headers, cred.service)
            if protocol == "rest-xml":
                return error(
                    protocol,
                    "InvalidAccessKeyId",
                    "The AWS Access Key Id you provided does not exist in our records.",
                )
            return error(
                protocol,
                "UnrecognizedClientException"
                if protocol == "json"
                else "InvalidClientTokenId",
                "The security token included in the request is invalid.",
            )
        if cred.security_token != session.session_token:
            return error(
                _guess_protocol(headers, cred.service),
                "InvalidToken" if cred.service == "s3" else "InvalidClientTokenId",
                "The provided token is malformed or otherwise invalid.",
            )
        secret = session.secret_access_key
        caller = sts.Caller(session.arn, session.user_id, session.account, session)
    try:
        sigv4.verify(request.method, raw_path, raw_query, headers, body, cred, secret)
    except sigv4.SignatureError as err:
        return error(_guess_protocol(headers, cred.service), err.code, err.message)

    op = operations.identify(
        cred.service, request.method, raw_path, raw_query, headers, body
    )
    if op is None:
        if session is not None:
            return error(
                _guess_protocol(headers, cred.service),
                "AccessDenied",
                f"User: {caller.arn} is not authorized to perform this call: oblako's "
                "gateway can't tell which operation it is",
            )
        return await forward(request, _moto_url(), raw_path, raw_query, body)

    ctx = authz.Context(
        account=caller.account,
        region=cred.region,
        principal_arn=caller.arn,
        role_arn=session.role_arn if session else caller.arn,
        user_id=caller.user_id,
        source_ip=request.client.host if request.client else "127.0.0.1",
        principal_type="AssumedRole" if session else "Account",
    )

    if op.service == "sts" and op.name == "GetCallerIdentity":
        return _xml_response(sts.get_caller_identity(caller))

    if session is not None:
        needed, keys = await run_in_threadpool(
            authz.checks, op, headers, body, ctx, resolve
        )
        statements = await run_in_threadpool(role_statements, session.role_arn)
        for action, resource in needed:
            decision = evaluator.evaluate(statements, action, resource, keys)
            if decision != evaluator.ALLOW:
                return error(
                    _protocol(op),
                    "AccessDeniedException"
                    if _protocol(op) in ("json", "rest-json", "smithy-rpc-v2-cbor")
                    else "AccessDenied",
                    _denied_message(caller.arn, action, resource, decision),
                )

    if op.service == "sts":
        params = _form(headers, body, raw_query)
        if op.name == "AssumeRole":
            return await _sts_call(
                "AssumeRole",
                sts.assume_role,
                _admin_client("iam"),
                params,
                caller,
                ctx.keys(),
            )
        if op.name == "AssumeRoleWithWebIdentity":
            return await _sts_call(
                "AssumeRoleWithWebIdentity",
                sts.assume_role_with_web_identity,
                _admin_client("iam"),
                params,
            )
        if session is not None:
            return error(
                "query",
                "AccessDenied",
                f"Cannot call {op.name} with session credentials",
            )

    return await forward(request, backend_for(op.service_id), raw_path, raw_query, body)


async def forward(
    request: Request, base: str, raw_path: str, raw_query: str, body: bytes
) -> Response:
    """Send the request on to an oblako endpoint and stream its answer back."""
    url = base + raw_path + (f"?{raw_query}" if raw_query else "")
    headers = [
        (k, v) for k, v in request.headers.items() if k.lower() not in _HOP_BY_HOP
    ]
    client = httpx.AsyncClient(timeout=httpx.Timeout(300, connect=10))
    upstream_request = client.build_request(
        request.method, url, content=body, headers=headers
    )
    try:
        upstream = await client.send(upstream_request, stream=True)
    except httpx.HTTPError as err:
        await client.aclose()
        return error(
            "query",
            "ServiceUnavailable",
            f"oblako's endpoint {base} didn't answer: {err}",
            status=503,
        )

    async def close() -> None:
        """Release the upstream connection once the answer is sent."""
        await upstream.aclose()
        await client.aclose()

    response_headers = {
        k: v
        for k, v in upstream.headers.multi_items()
        if k.lower() not in _HOP_BY_HOP - {"content-length"}
    }
    return StreamingResponse(
        _raw(upstream),
        status_code=upstream.status_code,
        headers=response_headers,
        background=BackgroundTask(close),
    )


async def _raw(upstream: httpx.Response) -> Iterable[bytes]:
    """Yield the upstream body as sent (still encoded, if it was)."""
    async for chunk in upstream.aiter_raw():
        yield chunk


def create_app() -> Starlette:
    """Build the gateway's ASGI app."""
    methods = ["GET", "PUT", "POST", "DELETE", "HEAD", "PATCH", "OPTIONS"]
    return Starlette(routes=[Route("/{path:path}", handle, methods=methods)])


app = create_app()
