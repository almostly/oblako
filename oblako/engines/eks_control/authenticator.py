"""Check an ``aws eks get-token`` token and say which IAM identity sent it.

``aws eks get-token`` (and ``aws-iam-authenticator token``) presigns an STS
``GetCallerIdentity`` request, with the cluster's name in the signed
``x-k8s-aws-id`` header, and sends it to the API server as the bearer token
``k8s-aws-v1.<base64url of the URL>``. On EKS, the authenticator sends that
request to STS to learn who signed it.

oblako checks it where the credentials are known, instead of calling STS: the
signature must verify with the secret of a role session the IAM gateway's STS
issued, or of the ``oblako`` profile's keys (the account's root user). Like
aws-iam-authenticator, it accepts only ``GetCallerIdentity``, requires the
cluster's name in ``x-k8s-aws-id``, and honors a token for 15 minutes after it
was signed, whatever ``X-Amz-Expires`` says.
"""

from __future__ import annotations

import base64
import binascii
from dataclasses import dataclass
from urllib.parse import parse_qsl, urlsplit

from oblako.engines.iam import sessions
from oblako.engines.iam_gateway import sigv4

PREFIX = "k8s-aws-v1."
CLUSTER_HEADER = "x-k8s-aws-id"
TOKEN_LIFETIME = 15 * 60  # seconds, as aws-iam-authenticator allows


class TokenRejected(Exception):
    """The token doesn't prove an IAM identity for this cluster."""


@dataclass
class Caller:
    """The IAM identity that signed a token."""

    arn: str  # assumed-role session ARN, or the account root
    account: str
    user_id: str


def _url(token: str) -> str:
    """Decode the presigned URL inside a token."""
    if not token.startswith(PREFIX):
        raise TokenRejected("not an EKS token (no k8s-aws-v1. prefix)")
    body = token[len(PREFIX) :]
    try:
        return base64.urlsafe_b64decode(body + "=" * (-len(body) % 4)).decode()
    except (binascii.Error, UnicodeDecodeError) as err:
        raise TokenRejected("the token is not base64url") from err


def _secret_for(access_key_id: str, security_token: str | None):
    """Return (secret, caller) for a known access key, or raise TokenRejected."""
    from oblako import config
    from oblako.engines.iam_gateway.app import admin_keys

    admin = admin_keys()
    if admin and access_key_id == admin[0]:
        account = config.account_id()
        return admin[1], Caller(f"arn:aws:iam::{account}:root", account, account)
    session = sessions.lookup(access_key_id)
    if session is None:
        raise TokenRejected("the token was signed with keys oblako didn't issue")
    if security_token != session.session_token:
        raise TokenRejected("the token's session token doesn't match its keys")
    return session.secret_access_key, Caller(
        session.arn, session.account, session.user_id
    )


def verify(token: str, cluster_name: str) -> Caller:
    """Return the IAM caller that signed a get-token token for this cluster."""
    url = urlsplit(_url(token))
    if url.scheme not in ("http", "https") or url.path not in ("", "/"):
        raise TokenRejected("the token is not a presigned STS URL")
    query = dict(parse_qsl(url.query, keep_blank_values=True))
    if query.get("Action") != "GetCallerIdentity":
        raise TokenRejected("the token must presign sts:GetCallerIdentity")
    headers = {"host": [url.netloc], CLUSTER_HEADER: [cluster_name]}
    try:
        cred = sigv4.parse({}, url.query)
    except sigv4.SignatureError as err:
        raise TokenRejected(err.message) from err
    if cred is None or not cred.presigned:
        raise TokenRejected("the token is not a presigned URL")
    if cred.service != "sts":
        raise TokenRejected("the token is not signed for STS")
    if CLUSTER_HEADER not in cred.signed_headers:
        raise TokenRejected(f"the token doesn't sign {CLUSTER_HEADER}")
    cred.expires = TOKEN_LIFETIME
    secret, caller = _secret_for(cred.access_key_id, cred.security_token)
    try:
        sigv4.verify("GET", url.path or "/", url.query, headers, b"", cred, secret)
    except sigv4.SignatureError as err:
        # a token for another cluster fails here: x-k8s-aws-id is signed
        raise TokenRejected(f"{err.code}: {err.message}") from err
    return caller


def caller_of_key(access_key_id: str) -> str | None:
    """Return the ARN behind an access key oblako knows, or None (for CreateCluster's creator)."""
    from oblako import config
    from oblako.engines.iam_gateway.app import admin_keys

    admin = admin_keys()
    if admin and access_key_id == admin[0]:
        return f"arn:aws:iam::{config.account_id()}:root"
    session = sessions.lookup(access_key_id)
    return session.arn if session else None
