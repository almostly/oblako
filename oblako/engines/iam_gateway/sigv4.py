"""Check AWS Signature Version 4 on an incoming request, as AWS does.

The gateway rebuilds the canonical request from what arrived (method, path as
sent, query, the headers the client says it signed, and the payload hash),
derives the signing key from the secret it holds for the access key, and
compares signatures. It handles the ``Authorization`` header and presigned
URLs (``X-Amz-Signature`` in the query), and refuses requests more than 15
minutes off the clock, or presigned URLs past their expiry.

Streaming uploads (``STREAMING-*`` payload hashes) are checked on their seed
signature only; their chunks pass through unverified.
"""

from __future__ import annotations

import datetime as dt
import hashlib
import hmac
from dataclasses import dataclass
from urllib.parse import quote, unquote

from botocore.utils import normalize_url_path

ALGORITHM = "AWS4-HMAC-SHA256"
UNSIGNED_PAYLOAD = "UNSIGNED-PAYLOAD"
EMPTY_SHA256 = hashlib.sha256(b"").hexdigest()
MAX_SKEW = 15 * 60  # seconds, as AWS allows
# services whose canonical URI is the path as sent (no normalizing, no re-encoding)
_RAW_PATH_SERVICES = {"s3", "s3-object-lambda", "s3express"}


class SignatureError(Exception):
    """The request's signature can't be checked or doesn't match."""

    def __init__(self, code: str, message: str):
        """Keep the AWS error code (SignatureDoesNotMatch, ...) with the message."""
        super().__init__(message)
        self.code = code
        self.message = message


@dataclass
class Credential:
    """What a request's credential scope says."""

    access_key_id: str
    date: str  # YYYYMMDD
    region: str
    service: str
    signed_headers: list[str]
    signature: str
    amz_date: str  # YYYYMMDDTHHMMSSZ
    presigned: bool
    expires: int | None = None
    security_token: str | None = None

    @property
    def scope(self) -> str:
        """Return the credential scope, ``date/region/service/aws4_request``."""
        return f"{self.date}/{self.region}/{self.service}/aws4_request"


def _parse_query(raw_query: str) -> list[tuple[str, str]]:
    """Split a raw query string into decoded (key, value) pairs, keeping order."""
    pairs = []
    if not raw_query:
        return pairs
    for part in raw_query.split("&"):
        if not part:
            continue
        key, _, value = part.partition("=")
        pairs.append((unquote(key), unquote(value)))
    return pairs


def parse(headers: dict[str, list[str]], raw_query: str) -> Credential | None:
    """Return the request's SigV4 credential, or None if it isn't signed.

    ``headers`` maps lower-case names to their values. Raises
    :class:`SignatureError` for a malformed signature.
    """
    auth = (headers.get("authorization") or [""])[0]
    query = dict(_parse_query(raw_query))
    if auth:
        if not auth.startswith(ALGORITHM + " "):
            raise SignatureError(
                "IncompleteSignature", f"only {ALGORITHM} signatures are accepted"
            )
        fields = {}
        for item in auth[len(ALGORITHM) + 1 :].split(","):
            key, _, value = item.strip().partition("=")
            fields[key] = value
        try:
            credential = fields["Credential"]
            signed = fields["SignedHeaders"]
            signature = fields["Signature"]
        except KeyError as err:
            raise SignatureError(
                "IncompleteSignature", f"the Authorization header lacks {err.args[0]}"
            ) from err
        amz_date = (headers.get("x-amz-date") or [""])[0]
        if not amz_date:
            raise SignatureError("IncompleteSignature", "X-Amz-Date is missing")
        token = (headers.get("x-amz-security-token") or [None])[0]
        presigned, expires = False, None
    elif "X-Amz-Signature" in query:
        if query.get("X-Amz-Algorithm") != ALGORITHM:
            raise SignatureError(
                "IncompleteSignature", f"only {ALGORITHM} signatures are accepted"
            )
        try:
            credential = query["X-Amz-Credential"]
            signed = query["X-Amz-SignedHeaders"]
            signature = query["X-Amz-Signature"]
            amz_date = query["X-Amz-Date"]
            expires = int(query.get("X-Amz-Expires", "604800"))
        except (KeyError, ValueError) as err:
            raise SignatureError(
                "AuthorizationQueryParametersError",
                "the presigned URL lacks a SigV4 query parameter",
            ) from err
        token = query.get("X-Amz-Security-Token")
        presigned = True
    else:
        return None
    parts = credential.split("/")
    if len(parts) != 5 or parts[4] != "aws4_request":
        raise SignatureError("IncompleteSignature", f"bad credential {credential!r}")
    return Credential(
        access_key_id=parts[0],
        date=parts[1],
        region=parts[2],
        service=parts[3],
        signed_headers=[h.strip().lower() for h in signed.split(";") if h.strip()],
        signature=signature,
        amz_date=amz_date,
        presigned=presigned,
        expires=expires,
        security_token=token,
    )


def canonical_uri(raw_path: str, service: str) -> str:
    """Return the canonical URI: S3 signs the path as sent, others normalize and re-encode."""
    if service in _RAW_PATH_SERVICES:
        return raw_path or "/"
    return quote(normalize_url_path(raw_path), safe="/~")


def canonical_query(raw_query: str, presigned: bool) -> str:
    """Return the canonical query string (sorted, URI-encoded; no X-Amz-Signature)."""
    pairs = [
        (quote(k, safe="-_.~"), quote(v, safe="-_.~"))
        for k, v in _parse_query(raw_query)
        if not (presigned and k == "X-Amz-Signature")
    ]
    return "&".join(f"{k}={v}" for k, v in sorted(pairs))


def _header_value(values: list[str]) -> str:
    """Trim a header's values and collapse inner spaces; join repeats with commas."""
    return ",".join(" ".join(v.split()) for v in values)


def canonical_request(
    method: str,
    raw_path: str,
    raw_query: str,
    headers: dict[str, list[str]],
    cred: Credential,
    payload_hash: str,
) -> str:
    """Build the canonical request the client signed."""
    lines = [
        method.upper(),
        canonical_uri(raw_path, cred.service),
        canonical_query(raw_query, cred.presigned),
    ]
    missing = [h for h in cred.signed_headers if h not in headers]
    if missing:
        raise SignatureError(
            "SignatureDoesNotMatch",
            f"signed header {missing[0]!r} is not in the request",
        )
    lines.append(
        "".join(f"{h}:{_header_value(headers[h])}\n" for h in cred.signed_headers)
    )
    lines.append(";".join(cred.signed_headers))
    lines.append(payload_hash)
    return "\n".join(lines)


def _hmac(key: bytes, msg: str) -> bytes:
    """HMAC-SHA256."""
    return hmac.new(key, msg.encode(), hashlib.sha256).digest()


def signature(secret: str, cred: Credential, canonical: str) -> str:
    """Return the hex signature of a canonical request with the secret key."""
    string_to_sign = "\n".join(
        [
            ALGORITHM,
            cred.amz_date,
            cred.scope,
            hashlib.sha256(canonical.encode()).hexdigest(),
        ]
    )
    key = _hmac(("AWS4" + secret).encode(), cred.date)
    for part in (cred.region, cred.service, "aws4_request"):
        key = _hmac(key, part)
    return hmac.new(key, string_to_sign.encode(), hashlib.sha256).hexdigest()


def payload_hashes(
    headers: dict[str, list[str]], body: bytes, cred: Credential
) -> list[str]:
    """Return the payload hashes the client may have signed, checking a declared one.

    A presigned URL with no declared hash was signed over ``UNSIGNED-PAYLOAD``
    (S3, and some SDKs for every service) or over the body's hash (botocore for
    services other than S3); either binds the same request, so both are tried.
    """
    declared = (headers.get("x-amz-content-sha256") or [None])[0]
    if cred.presigned:
        if declared:
            return [declared]
        body_hash = hashlib.sha256(body).hexdigest()
        if cred.service in _RAW_PATH_SERVICES:
            return [UNSIGNED_PAYLOAD, body_hash]
        return [body_hash, UNSIGNED_PAYLOAD]
    return [payload_hash(headers, body, cred)]


def payload_hash(headers: dict[str, list[str]], body: bytes, cred: Credential) -> str:
    """Return the payload hash a header-signed request signed, checking it against the body."""
    declared = (headers.get("x-amz-content-sha256") or [None])[0]
    if cred.presigned:
        return payload_hashes(headers, body, cred)[0]
    if declared is None:
        return hashlib.sha256(body).hexdigest()
    if declared == UNSIGNED_PAYLOAD or declared.startswith("STREAMING-"):
        return declared
    if declared != hashlib.sha256(body).hexdigest():
        raise SignatureError(
            "XAmzContentSHA256Mismatch",
            "the x-amz-content-sha256 you specified did not match what we received",
        )
    return declared


def check_time(cred: Credential, now: dt.datetime | None = None) -> None:
    """Refuse a request too far off the clock, or a presigned URL past its expiry."""
    now = now or dt.datetime.now(dt.timezone.utc)
    try:
        signed_at = dt.datetime.strptime(cred.amz_date, "%Y%m%dT%H%M%SZ").replace(
            tzinfo=dt.timezone.utc
        )
    except ValueError as err:
        raise SignatureError(
            "IncompleteSignature", f"bad X-Amz-Date {cred.amz_date!r}"
        ) from err
    if not cred.amz_date.startswith(cred.date):
        raise SignatureError(
            "SignatureDoesNotMatch", "the credential date doesn't match X-Amz-Date"
        )
    age = (now - signed_at).total_seconds()
    if cred.presigned:
        if age > (cred.expires or 0) or age < -MAX_SKEW:
            raise SignatureError("AccessDenied", "Request has expired")
    elif abs(age) > MAX_SKEW:
        raise SignatureError(
            "RequestTimeTooSkewed",
            "The difference between the request time and the current time is too large.",
        )


def verify(
    method: str,
    raw_path: str,
    raw_query: str,
    headers: dict[str, list[str]],
    body: bytes,
    cred: Credential,
    secret: str,
) -> None:
    """Raise :class:`SignatureError` unless the request was signed with ``secret``."""
    check_time(cred)
    for candidate in payload_hashes(headers, body, cred):
        canonical = canonical_request(
            method, raw_path, raw_query, headers, cred, candidate
        )
        if hmac.compare_digest(signature(secret, cred, canonical), cred.signature):
            return
    raise SignatureError(
        "SignatureDoesNotMatch",
        "The request signature we calculated does not match the signature you "
        "provided. Check your AWS Secret Access Key and signing method.",
    )
