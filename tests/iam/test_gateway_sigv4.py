"""The gateway's SigV4 check accepts what botocore signs and nothing else."""

from urllib.parse import urlsplit

import pytest
from botocore.auth import S3SigV4Auth, S3SigV4QueryAuth, SigV4Auth
from botocore.awsrequest import AWSRequest
from botocore.credentials import Credentials

from oblako.engines.iam_gateway import sigv4

CREDS = Credentials("ASIAEXAMPLEEXAMPLE01", "s3cr3t-s3cr3t", "tok3n")


def _incoming(request: AWSRequest):
    """Return what the gateway sees of a signed request."""
    prepared = request.prepare()
    parts = urlsplit(prepared.url)
    headers: dict[str, list[str]] = {}
    for key, value in prepared.headers.items():
        headers.setdefault(key.lower(), []).append(value)
    headers.setdefault("host", [parts.netloc])
    body = prepared.body or b""
    if isinstance(body, str):
        body = body.encode()
    return prepared.method, parts.path, parts.query, headers, body


def _check(request, secret="s3cr3t-s3cr3t"):
    method, path, query, headers, body = _incoming(request)
    cred = sigv4.parse(headers, query)
    sigv4.verify(method, path, query, headers, body, cred, secret)
    return cred


def test_json_service_signature():
    req = AWSRequest(
        method="POST",
        url="http://localhost:8019/",
        data=b'{"SecretId":"db/password"}',
        headers={"X-Amz-Target": "secretsmanager.GetSecretValue"},
    )
    SigV4Auth(CREDS, "secretsmanager", "us-east-1").add_auth(req)
    cred = _check(req)
    assert cred.service == "secretsmanager"
    assert cred.security_token == "tok3n"
    with pytest.raises(sigv4.SignatureError) as err:
        _check(req, secret="wrong")
    assert err.value.code == "SignatureDoesNotMatch"


def test_s3_path_with_odd_key_and_query():
    req = AWSRequest(
        method="GET",
        url="http://localhost:8019/bucket/dir/a%20b%2Bc%3D.txt?versionId=x%2By&tagging",
    )
    S3SigV4Auth(CREDS, "s3", "us-east-1").add_auth(req)
    assert _check(req).service == "s3"


def test_tampered_body_is_refused():
    req = AWSRequest(
        method="PUT",
        url="http://localhost:8019/bucket/key",
        data=b"hello",
    )
    S3SigV4Auth(CREDS, "s3", "us-east-1").add_auth(req)
    method, path, query, headers, _ = _incoming(req)
    cred = sigv4.parse(headers, query)
    with pytest.raises(sigv4.SignatureError) as err:
        sigv4.verify(method, path, query, headers, b"HELLO", cred, "s3cr3t-s3cr3t")
    assert err.value.code == "XAmzContentSHA256Mismatch"


def test_presigned_url():
    req = AWSRequest(method="GET", url="http://localhost:8019/bucket/key.txt")
    S3SigV4QueryAuth(CREDS, "s3", "us-east-1", expires=300).add_auth(req)
    cred = _check(req)
    assert cred.presigned and cred.security_token == "tok3n"


def test_unsigned_request_parses_to_none():
    assert sigv4.parse({"host": ["x"]}, "Action=AssumeRoleWithWebIdentity") is None


def test_presigned_non_s3_url_signs_the_empty_body():
    """botocore presigns services other than S3 over the empty body's hash."""
    from botocore.auth import SigV4QueryAuth

    req = AWSRequest(
        method="GET",
        url="http://localhost:8019/?Action=GetCallerIdentity&Version=2011-06-15",
    )
    SigV4QueryAuth(CREDS, "sts", "us-east-1", expires=60).add_auth(req)
    assert _check(req).presigned
