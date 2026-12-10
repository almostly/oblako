"""Tell which AWS operation a request calls, and with what input, from botocore's models.

The gateway has to know the operation behind a request to name the IAM action
it needs, and its input to name the resources. botocore ships the same service
models the SDKs build requests from, so the gateway reads them backwards:

* JSON services name the operation in ``X-Amz-Target`` (``secretsmanager.GetSecretValue``);
* query services (IAM, STS, SNS, EC2 ...) send ``Action=...`` in the form body or query;
* RPC v2 CBOR services (CloudWatch) put it in the path, ``/service/<S>/operation/<Op>``;
* REST services (S3, Lambda, EKS ...) are matched on method and URI template
  (``GET /{Bucket}/{Key+}`` is ``s3:GetObject``), the most specific template winning.

Input comes back flat, by member name: URI labels, query-string and header
members, and the top level of a JSON or form body.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from functools import lru_cache
from urllib.parse import parse_qsl, unquote

import botocore.session

# The botocore services oblako serves (the gateway forwards these).
SERVICES = (
    "s3",
    "s3control",
    "dynamodb",
    "dynamodbstreams",
    "secretsmanager",
    "ssm",
    "kms",
    "sqs",
    "sns",
    "iam",
    "sts",
    "logs",
    "cloudwatch",
    "events",
    "ecs",
    "eks",
    "lambda",
    "ec2",
    "kinesis",
    "firehose",
    "athena",
    "glue",
    "ecr",
    "stepfunctions",
    "rds",
    "rds-data",
    "redshift",
    "redshift-data",
    "redshift-serverless",
    "sagemaker",
    "sagemaker-runtime",
    "sagemaker-featurestore-runtime",
    "bedrock",
    "bedrock-runtime",
    "s3vectors",
    "s3tables",
    "appconfig",
    "appconfigdata",
    "cloudformation",
    "apigateway",
    "mwaa",
    "elbv2",
)


@dataclass
class Operation:
    """The operation a request calls."""

    service: str  # botocore service name, e.g. "secretsmanager"
    service_id: str  # e.g. "Secrets Manager" (names its AWS_ENDPOINT_URL_* variable)
    signing_name: str
    name: str  # e.g. "GetSecretValue"
    params: dict = field(default_factory=dict)


@lru_cache(maxsize=1)
def _session():
    """Return a botocore session for loading models (once)."""
    return botocore.session.get_session()


@lru_cache(maxsize=None)
def _model(service: str):
    """Return a botocore service model."""
    return _session().get_service_model(service)


def signing_name(service: str) -> str:
    """Return the name a service's requests are signed with."""
    meta = _model(service).metadata
    return meta.get("signingName") or meta["endpointPrefix"]


@lru_cache(maxsize=1)
def _by_signing_name() -> dict[str, list[str]]:
    """Return the served services grouped by signing name."""
    available = set(_session().get_available_services())
    groups: dict[str, list[str]] = {}
    for service in SERVICES:
        if service in available:
            groups.setdefault(signing_name(service), []).append(service)
    return groups


def candidates(signing: str) -> list[str]:
    """Return the served services that sign with this name."""
    return _by_signing_name().get(signing, [])


@lru_cache(maxsize=None)
def _targets() -> dict[str, str]:
    """Return ``{targetPrefix: service}`` for the JSON-protocol services."""
    found = {}
    for services in _by_signing_name().values():
        for service in services:
            prefix = _model(service).metadata.get("targetPrefix")
            if prefix:
                found[prefix] = service
    return found


# -----------------------------------------------------------------------------------------------
# REST URI templates
# -----------------------------------------------------------------------------------------------


@dataclass
class _Template:
    """One REST operation's method + URI template, compiled."""

    service: str
    operation: str
    method: str
    path: re.Pattern
    labels: list[str]
    query: dict[str, str | None]  # literal query keys the URI requires (value or None)
    score: int


def _compile(service: str, operation: str, method: str, uri: str) -> _Template:
    """Compile ``/{Bucket}/{Key+}?tagging`` into a path regex and required query."""
    path, _, query = uri.partition("?")
    labels: list[str] = []
    regex = ""
    literal = 0
    for piece in re.split(r"(\{[^}]+\})", path):
        if piece.startswith("{") and piece.endswith("}"):
            name = piece[1:-1]
            greedy = name.endswith("+")
            name = name.rstrip("+")
            labels.append(name)
            regex += f"(?P<{_group(name)}>{'.+' if greedy else '[^/]+'})"
        else:
            regex += re.escape(piece)
            literal += len(piece.strip("/"))
    required: dict[str, str | None] = {}
    for item in query.split("&") if query else []:
        key, eq, value = item.partition("=")
        required[key] = value if eq else None
    # more literal path and more required query keys = more specific
    score = literal * 10 + len(required) * 100 - sum(1 for _ in labels)
    return _Template(
        service,
        operation,
        method.upper(),
        re.compile(f"^{regex}/?$"),
        labels,
        required,
        score,
    )


def _group(name: str) -> str:
    """Return a regex group name for a URI label."""
    return "L_" + re.sub(r"\W", "_", name)


@lru_cache(maxsize=None)
def _templates(service: str) -> list[_Template]:
    """Return a REST service's compiled operation templates, most specific first."""
    model = _model(service)
    compiled = []
    for name in model.operation_names:
        http = model.operation_model(name).http
        if "requestUri" in http:
            compiled.append(
                _compile(service, name, http.get("method", "POST"), http["requestUri"])
            )
    compiled.sort(key=lambda t: t.score, reverse=True)
    return compiled


def _match_rest(services, method: str, path: str, query: dict[str, str]):
    """Return the best (template, labels) for a REST request, or None."""
    best = None
    for service in services:
        for template in _templates(service):
            if template.method != method.upper():
                continue
            if any(
                key not in query or (value is not None and query[key] != value)
                for key, value in template.query.items()
            ):
                continue
            match = template.path.match(path)
            if match is None:
                continue
            if best is None or template.score > best[0].score:
                labels = {
                    name: unquote(match.group(_group(name))) for name in template.labels
                }
                best = (template, labels)
            break  # templates are sorted: the first match is this service's best
    return best


# -----------------------------------------------------------------------------------------------
# Input
# -----------------------------------------------------------------------------------------------


def _rest_params(service: str, operation: str, labels, query, headers, body) -> dict:
    """Collect a REST operation's input by member name."""
    shape = _model(service).operation_model(operation).input_shape
    params: dict = {}
    if shape is None:
        return params
    by_location: dict[tuple[str, str], str] = {}
    for member, member_shape in shape.members.items():
        ser = member_shape.serialization
        location = ser.get("location")
        if location:
            by_location[(location, ser.get("name", member).lower())] = member
    for name, value in labels.items():
        params[by_location.get(("uri", name.lower()), name)] = value
    for key, value in query.items():
        member = by_location.get(("querystring", key.lower()))
        if member:
            params[member] = value
    for key, values in headers.items():
        member = by_location.get(("header", key.lower()))
        if member:
            params[member] = values[0]
    if body and _model(service).metadata.get("protocol") == "rest-json":
        try:
            decoded = json.loads(body)
        except ValueError:
            decoded = None
        if isinstance(decoded, dict):
            for key, value in decoded.items():
                params.setdefault(key, value)
    return params


def identify(
    signing: str,
    method: str,
    path: str,
    raw_query: str,
    headers: dict[str, list[str]],
    body: bytes,
) -> Operation | None:
    """Return the operation a request calls, or None if no served service has it."""
    query = dict(parse_qsl(raw_query, keep_blank_values=True))
    services = candidates(signing)
    target = (headers.get("x-amz-target") or [""])[0]
    content_type = (headers.get("content-type") or [""])[0]

    if target and "." in target:
        prefix, _, name = target.rpartition(".")
        service = _targets().get(prefix)
        if service:
            try:
                params = json.loads(body) if body else {}
            except ValueError:
                params = {}
            return _operation(service, name, params if isinstance(params, dict) else {})

    smithy = re.match(r"^/service/([^/]+)/operation/([^/]+)$", path)
    if smithy:
        service = _targets().get(smithy.group(1))
        if service:
            return _operation(service, smithy.group(2), {})

    form = {}
    if "x-www-form-urlencoded" in content_type and body:
        form = dict(parse_qsl(body.decode(errors="replace"), keep_blank_values=True))
    action = form.get("Action") or query.get("Action")
    if action:
        for service in services or ("sts",):
            if action in _model(service).operation_names:
                return _operation(service, action, {**query, **form})

    found = _match_rest(services, method, path, query)
    if found:
        template, labels = found
        params = _rest_params(
            template.service, template.operation, labels, query, headers, body
        )
        return _operation(template.service, template.operation, params)
    return None


def _operation(service: str, name: str, params: dict) -> Operation:
    """Build an Operation for a service."""
    meta = _model(service).metadata
    return Operation(
        service=service,
        service_id=meta.get("serviceId", service),
        signing_name=signing_name(service),
        name=name,
        params=params,
    )
