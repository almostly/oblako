"""OIDC issuers for EKS clusters: the keys that sign service-account tokens.

An EKS cluster has an OIDC issuer (``https://oidc.eks.<region>.amazonaws.com/id/<ID>``)
whose key signs the projected service-account tokens pods get. IAM trusts the
issuer through an OIDC identity provider, and STS's ``AssumeRoleWithWebIdentity``
verifies a token against the issuer's public keys (JWKS) before it checks the
role's trust policy.

oblako keeps one RSA key per issuer under ``~/.oblako/iam/oidc/<ID>/``. The kind
cluster behind an EKS cluster signs its tokens with that key (``sa.key``), so
oblako's STS can verify them locally: it never fetches the issuer URL, which
would leave the machine. :func:`sign` mints a token with the same key for a
container that runs outside a cluster.
"""

from __future__ import annotations

import base64
import hashlib
import json
import os
import secrets
import time
from dataclasses import dataclass
from pathlib import Path

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding, rsa


class TokenError(ValueError):
    """A web identity token that isn't valid (STS answers InvalidIdentityToken)."""


def state_dir() -> Path:
    """Return the directory oblako keeps IAM state in (``OBLAKO_IAM_DIR`` overrides)."""
    return Path(os.environ.get("OBLAKO_IAM_DIR") or Path.home() / ".oblako" / "iam")


def _b64url(data: bytes) -> str:
    """Base64url without padding, as JOSE uses."""
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def _unb64url(text: str) -> bytes:
    """Decode base64url with or without padding."""
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def _key_id(public_key) -> str:
    """Return the key id Kubernetes gives a signing key: sha256 of its DER, base64url."""
    der = public_key.public_bytes(
        serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo
    )
    return _b64url(hashlib.sha256(der).digest())


@dataclass(frozen=True)
class Issuer:
    """One OIDC issuer and the files of its signing key."""

    url: str  # https://oidc.eks.<region>.amazonaws.com/id/<ID>
    directory: Path

    @property
    def id(self) -> str:
        """Return the issuer's id, the last part of its URL."""
        return self.url.rsplit("/", 1)[-1]

    @property
    def host_path(self) -> str:
        """Return the issuer without its scheme, as IAM names the provider and its keys."""
        return self.url.removeprefix("https://")

    @property
    def private_key_file(self) -> Path:
        """Return the PEM private key (``sa.key``, as kubeadm names it)."""
        return self.directory / "sa.key"

    @property
    def public_key_file(self) -> Path:
        """Return the PEM public key (``sa.pub``)."""
        return self.directory / "sa.pub"

    def private_key(self):
        """Load the signing key."""
        return serialization.load_pem_private_key(
            self.private_key_file.read_bytes(), password=None
        )

    def public_key(self):
        """Load the verification key."""
        return serialization.load_pem_public_key(self.public_key_file.read_bytes())

    def kid(self) -> str:
        """Return the key id tokens carry in their header."""
        return _key_id(self.public_key())

    def jwks(self) -> dict:
        """Return the issuer's JSON Web Key Set."""
        numbers = self.public_key().public_numbers()

        def b64int(n: int) -> str:
            """Encode an integer as base64url big-endian bytes."""
            return _b64url(n.to_bytes((n.bit_length() + 7) // 8, "big"))

        return {
            "keys": [
                {
                    "kty": "RSA",
                    "use": "sig",
                    "alg": "RS256",
                    "kid": self.kid(),
                    "n": b64int(numbers.n),
                    "e": b64int(numbers.e),
                }
            ]
        }

    def discovery(self) -> dict:
        """Return the issuer's OpenID discovery document."""
        return {
            "issuer": self.url,
            "jwks_uri": f"{self.url}/keys",
            "authorization_endpoint": "urn:kubernetes:programmatic_authorization",
            "response_types_supported": ["id_token"],
            "subject_types_supported": ["public"],
            "id_token_signing_alg_values_supported": ["RS256"],
            "claims_supported": ["sub", "iss"],
        }


def _issuers_dir() -> Path:
    """Return the directory holding one folder per issuer."""
    return state_dir() / "oidc"


def new_issuer_id() -> str:
    """Return an issuer id in EKS's format: 32 upper-case hex digits."""
    return secrets.token_hex(16).upper()


def issuer_url(issuer_id: str, region: str, base: str | None = None) -> str:
    """Return an issuer URL: EKS's form, or under ``base`` (``https://localhost:8024``)."""
    if base:
        return f"{base.rstrip('/')}/id/{issuer_id}"
    return f"https://oidc.eks.{region}.amazonaws.com/id/{issuer_id}"


def create(
    region: str, issuer_id: str | None = None, base: str | None = None
) -> Issuer:
    """Create an issuer with a new 2048-bit RSA key (or return it, if it exists).

    The URL has EKS's form unless ``base`` is given: an issuer under an address
    oblako serves can be fetched, by Terraform's ``tls_certificate`` or eksctl.
    """
    issuer_id = issuer_id or new_issuer_id()
    url = issuer_url(issuer_id, region, base)
    existing = find(url)
    if existing is not None:
        return existing
    directory = _issuers_dir() / issuer_id
    directory.mkdir(parents=True, exist_ok=True)
    directory.chmod(0o700)
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    private = key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.TraditionalOpenSSL,  # kubeadm reads PKCS#1
        serialization.NoEncryption(),
    )
    public = key.public_key().public_bytes(
        serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo
    )
    (directory / "sa.key").write_bytes(private)
    (directory / "sa.key").chmod(0o600)
    (directory / "sa.pub").write_bytes(public)
    (directory / "issuer.json").write_text(json.dumps({"url": url}))
    return Issuer(url, directory)


def all_issuers() -> list[Issuer]:
    """Return every issuer oblako holds a key for."""
    root = _issuers_dir()
    if not root.is_dir():
        return []
    found = []
    for meta in sorted(root.glob("*/issuer.json")):
        try:
            url = json.loads(meta.read_text())["url"]
        except (ValueError, KeyError):
            continue
        found.append(Issuer(url, meta.parent))
    return found


def by_id(issuer_id: str) -> Issuer | None:
    """Return the issuer with this id, whatever its URL."""
    return next((i for i in all_issuers() if i.id == issuer_id), None)


def find(url: str) -> Issuer | None:
    """Return the issuer with this URL (scheme optional, trailing slash ignored)."""
    wanted = url.rstrip("/").removeprefix("https://")
    for issuer in all_issuers():
        if issuer.host_path == wanted:
            return issuer
    return None


def delete(url: str) -> bool:
    """Delete an issuer's keys; return False if oblako had none for it."""
    issuer = find(url)
    if issuer is None:
        return False
    for path in issuer.directory.iterdir():
        path.unlink()
    issuer.directory.rmdir()
    return True


def sign(issuer: Issuer, claims: dict) -> str:
    """Return an RS256 JWT with the issuer's key; ``iss`` is set to the issuer."""
    header = {"alg": "RS256", "kid": issuer.kid(), "typ": "JWT"}
    body = {"iss": issuer.url, **claims}
    signing_input = (
        _b64url(json.dumps(header, separators=(",", ":")).encode())
        + "."
        + _b64url(json.dumps(body, separators=(",", ":")).encode())
    )
    signature = issuer.private_key().sign(
        signing_input.encode(), padding.PKCS1v15(), hashes.SHA256()
    )
    return signing_input + "." + _b64url(signature)


def service_account_token(
    issuer: Issuer,
    namespace: str,
    service_account: str,
    audience: str = "sts.amazonaws.com",
    lifetime: int = 86400,
) -> str:
    """Mint a projected-style service-account token, as the kubelet would get one."""
    now = int(time.time())
    return sign(
        issuer,
        {
            "sub": f"system:serviceaccount:{namespace}:{service_account}",
            "aud": [audience],
            "iat": now,
            "nbf": now,
            "exp": now + lifetime,
            "kubernetes.io": {
                "namespace": namespace,
                "serviceaccount": {"name": service_account},
            },
        },
    )


def verify(token: str, leeway: int = 60) -> tuple[Issuer, dict]:
    """Verify a JWT against the issuer it names; return the issuer and its claims.

    Checks the RS256 signature with the issuer's key (the ``kid`` must match),
    then ``exp``, ``nbf`` and ``iat`` with ``leeway`` seconds of clock skew.
    Raises :class:`TokenError` for anything else.
    """
    parts = token.strip().split(".")
    if len(parts) != 3:
        raise TokenError("the token is not a JWT")
    try:
        header = json.loads(_unb64url(parts[0]))
        claims = json.loads(_unb64url(parts[1]))
        signature = _unb64url(parts[2])
    except ValueError as err:
        raise TokenError(f"the token can't be decoded: {err}") from err
    if not isinstance(header, dict) or not isinstance(claims, dict):
        raise TokenError("the token can't be decoded")
    if header.get("alg") != "RS256":
        raise TokenError(f"unsupported signing algorithm {header.get('alg')!r}")
    issuer = find(str(claims.get("iss", "")))
    if issuer is None:
        raise TokenError(f"no OpenID Connect issuer {claims.get('iss')!r} in oblako")
    if header.get("kid") not in (None, issuer.kid()):
        raise TokenError("the token was signed with a key the issuer doesn't publish")
    try:
        issuer.public_key().verify(
            signature,
            f"{parts[0]}.{parts[1]}".encode(),
            padding.PKCS1v15(),
            hashes.SHA256(),
        )
    except InvalidSignature as err:
        raise TokenError("the token's signature is not valid") from err
    now = time.time()
    try:
        if "exp" in claims and now > float(claims["exp"]) + leeway:
            raise TokenError("the token has expired")
        if "nbf" in claims and now + leeway < float(claims["nbf"]):
            raise TokenError("the token is not valid yet")
        if "iat" in claims and now + leeway < float(claims["iat"]):
            raise TokenError("the token was issued in the future")
    except (TypeError, ValueError) as err:
        raise TokenError("the token's time claims are not numbers") from err
    if not claims.get("sub"):
        raise TokenError("the token has no sub claim")
    return issuer, claims


def audiences(claims: dict) -> list[str]:
    """Return the token's ``aud`` claim as a list."""
    aud = claims.get("aud")
    if aud is None:
        return []
    return [aud] if isinstance(aud, str) else [str(a) for a in aud]
