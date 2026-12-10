"""STS as the IAM gateway answers it: role sessions whose credentials it then enforces.

* ``AssumeRoleWithWebIdentity`` (unsigned, as on AWS): verify the token against
  the issuer oblako holds its key for, find the IAM OIDC provider registered for
  that issuer, check the token's ``aud`` against the provider's client ids, then
  the role's trust policy with the token's claims as condition keys
  (``<issuer>:sub``, ``<issuer>:aud``, ``<issuer>:amr``), and mint a session.
* ``AssumeRole`` (signed): the caller's identity must be allowed by the role's
  trust policy, and its own policies must allow ``sts:AssumeRole`` on the role
  (the gateway checks the second before it gets here).
* ``GetCallerIdentity``: the caller's session.

Responses and errors are STS's XML.
"""

from __future__ import annotations

import json
import re
import secrets
from dataclasses import dataclass
from datetime import datetime, timezone
from urllib.parse import unquote
from xml.sax.saxutils import escape

from oblako.engines.iam import evaluator, oidc, sessions

NS = "https://sts.amazonaws.com/doc/2011-06-15/"
MIN_DURATION, MAX_DURATION, DEFAULT_DURATION = 900, 43200, 3600
_SESSION_NAME = re.compile(r"^[\w+=,.@-]{2,64}$")


class StsError(Exception):
    """An STS error response."""

    def __init__(self, code: str, message: str, status: int = 400):
        """Keep the STS error code and HTTP status with the message."""
        super().__init__(message)
        self.code = code
        self.message = message
        self.status = status


@dataclass
class Caller:
    """Who signed a request: a role session, or oblako's admin profile."""

    arn: str
    user_id: str
    account: str
    session: sessions.Session | None = None


def _iso(ts: float) -> str:
    """Format an epoch time as STS does."""
    return datetime.fromtimestamp(ts, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _request_id() -> str:
    """Return a request id in AWS's format."""
    h = secrets.token_hex(16)
    return f"{h[:8]}-{h[8:12]}-{h[12:16]}-{h[16:20]}-{h[20:]}"


def respond(operation: str, result: str) -> str:
    """Wrap an STS result in its response envelope."""
    return (
        f'<{operation}Response xmlns="{NS}">'
        f"<{operation}Result>{result}</{operation}Result>"
        f"<ResponseMetadata><RequestId>{_request_id()}</RequestId></ResponseMetadata>"
        f"</{operation}Response>"
    )


def error_xml(code: str, message: str, sender: bool = True) -> str:
    """Return an STS (query protocol) error document."""
    return (
        f'<ErrorResponse xmlns="{NS}"><Error>'
        f"<Type>{'Sender' if sender else 'Receiver'}</Type>"
        f"<Code>{escape(code)}</Code><Message>{escape(message)}</Message>"
        f"</Error><RequestId>{_request_id()}</RequestId></ErrorResponse>"
    )


def _credentials_xml(session: sessions.Session) -> str:
    """Return the Credentials and AssumedRoleUser elements for a session."""
    return (
        "<Credentials>"
        f"<AccessKeyId>{session.access_key_id}</AccessKeyId>"
        f"<SecretAccessKey>{escape(session.secret_access_key)}</SecretAccessKey>"
        f"<SessionToken>{escape(session.session_token)}</SessionToken>"
        f"<Expiration>{_iso(session.expiration)}</Expiration>"
        "</Credentials>"
        "<AssumedRoleUser>"
        f"<AssumedRoleId>{escape(session.user_id)}</AssumedRoleId>"
        f"<Arn>{escape(session.arn)}</Arn>"
        "</AssumedRoleUser>"
    )


def _duration(params: dict, role: dict) -> int:
    """Return the requested session duration, checked against the role's maximum."""
    try:
        duration = int(params.get("DurationSeconds") or DEFAULT_DURATION)
    except ValueError as err:
        raise StsError("ValidationError", "DurationSeconds must be a number") from err
    maximum = int(role.get("MaxSessionDuration") or DEFAULT_DURATION)
    if duration < MIN_DURATION or duration > MAX_DURATION:
        raise StsError(
            "ValidationError",
            f"1 validation error detected: Value '{duration}' at 'durationSeconds' "
            f"failed to satisfy constraint: Member must have value between "
            f"{MIN_DURATION} and {MAX_DURATION}",
        )
    if duration > maximum:
        raise StsError(
            "ValidationError",
            "The requested DurationSeconds exceeds the MaxSessionDuration set for "
            "this role.",
        )
    return duration


def _session_name(params: dict) -> str:
    """Return the RoleSessionName, checked against STS's pattern."""
    name = params.get("RoleSessionName") or ""
    if not _SESSION_NAME.match(name):
        raise StsError(
            "ValidationError",
            "1 validation error detected: Value at 'roleSessionName' failed to "
            r"satisfy constraint: Member must satisfy regular expression pattern: "
            r"[\w+=,.@-]*",
        )
    return name


def _role(iam, role_arn: str) -> dict:
    """Return the role an ARN names, or raise AccessDenied as STS does."""
    if not role_arn.startswith("arn:aws:iam::") or ":role/" not in role_arn:
        raise StsError("ValidationError", f"{role_arn} is not a valid role ARN")
    try:
        role = iam.get_role(RoleName=role_arn.rsplit("/", 1)[-1])["Role"]
    except Exception:
        role = None
    if role is None or role["Arn"] != role_arn:
        raise StsError(
            "AccessDenied",
            f"Not authorized to perform sts:AssumeRole on {role_arn}",
            403,
        )
    return role


def _trust(role: dict) -> dict:
    """Return a role's trust policy as a dict."""
    doc = role["AssumeRolePolicyDocument"]
    if isinstance(doc, str):
        try:
            doc = json.loads(unquote(doc))
        except ValueError:  # IAM refuses such a policy; moto may have kept it
            return {"Statement": []}
    return doc if isinstance(doc, dict) else {"Statement": []}


def _provider_for(iam, issuer: oidc.Issuer) -> tuple[str, list[str]]:
    """Return the IAM OIDC provider ARN and client ids registered for an issuer."""
    for entry in iam.list_open_id_connect_providers()["OpenIDConnectProviderList"]:
        arn = entry["Arn"]
        if arn.split(":oidc-provider/", 1)[-1] == issuer.host_path:
            provider = iam.get_open_id_connect_provider(OpenIDConnectProviderArn=arn)
            return arn, provider.get("ClientIDList", [])
    raise StsError(
        "InvalidIdentityToken",
        f"No OpenIDConnect provider found in your account for {issuer.url}",
    )


def assume_role_with_web_identity(iam, params: dict) -> str:
    """Answer AssumeRoleWithWebIdentity; return the response XML."""
    role_arn = params.get("RoleArn") or ""
    token = params.get("WebIdentityToken") or ""
    session_name = _session_name(params)
    try:
        issuer, claims = oidc.verify(token)
    except oidc.TokenError as err:
        raise StsError("InvalidIdentityToken", str(err)) from err
    provider_arn, client_ids = _provider_for(iam, issuer)
    audiences = oidc.audiences(claims)
    matched = [a for a in audiences if a in client_ids]
    if not matched:
        raise StsError("InvalidIdentityToken", "Incorrect token audience")
    role = _role(iam, role_arn)
    prefix = issuer.host_path
    context = {
        f"{prefix}:sub": claims["sub"],
        f"{prefix}:aud": matched[0],
        f"{prefix}:amr": claims.get("amr", []),
        "aws:FederatedProvider": provider_arn,
    }
    if not evaluator.trust_allows(
        _trust(role),
        "sts:AssumeRoleWithWebIdentity",
        federated=provider_arn,
        context=context,
    ):
        raise StsError(
            "AccessDenied",
            "Not authorized to perform sts:AssumeRoleWithWebIdentity",
            403,
        )
    session = sessions.mint(
        role_arn=role_arn,
        role_id=role["RoleId"],
        session_name=session_name,
        duration=_duration(params, role),
        source="web-identity",
        source_identity=claims["sub"],
        provider_arn=provider_arn,
        audience=matched[0],
    )
    return respond(
        "AssumeRoleWithWebIdentity",
        _credentials_xml(session)
        + f"<SubjectFromWebIdentityToken>{escape(claims['sub'])}</SubjectFromWebIdentityToken>"
        + f"<Provider>{escape(provider_arn)}</Provider>"
        + f"<Audience>{escape(matched[0])}</Audience>",
    )


def assume_role(iam, params: dict, caller: Caller, context: dict) -> str:
    """Answer AssumeRole for a signed caller; return the response XML."""
    role_arn = params.get("RoleArn") or ""
    session_name = _session_name(params)
    role = _role(iam, role_arn)
    trust = _trust(role)
    # a role session is matched by its role's ARN, as AWS matches trust principals
    principal = caller.session.role_arn if caller.session else caller.arn
    trust_context = {**context, "aws:PrincipalArn": principal}
    if params.get("ExternalId"):
        trust_context["sts:ExternalId"] = params["ExternalId"]
    if not evaluator.can_assume(trust, principal, trust_context):
        raise StsError(
            "AccessDenied",
            f"User: {caller.arn} is not authorized to perform: sts:AssumeRole on "
            f"resource: {role_arn}",
            403,
        )
    session = sessions.mint(
        role_arn=role_arn,
        role_id=role["RoleId"],
        session_name=session_name,
        duration=_duration(params, role),
        source="assume-role",
        source_identity=caller.arn,
    )
    return respond("AssumeRole", _credentials_xml(session))


def get_caller_identity(caller: Caller) -> str:
    """Answer GetCallerIdentity; return the response XML."""
    return respond(
        "GetCallerIdentity",
        f"<Arn>{escape(caller.arn)}</Arn>"
        f"<UserId>{escape(caller.user_id)}</UserId>"
        f"<Account>{caller.account}</Account>",
    )
