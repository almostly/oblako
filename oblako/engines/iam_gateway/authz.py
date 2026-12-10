"""Name the IAM actions and resources a call needs, and the request's condition keys.

One API call can need more than one permission: ``CopyObject`` needs
``s3:GetObject`` on the source and ``s3:PutObject`` on the target, a DynamoDB
``BatchGetItem`` needs ``dynamodb:BatchGetItem`` on every table it reads. So
:func:`checks` returns a list of (action, resource) pairs, and the call is
allowed only when every one is.

Resources are the ARNs AWS would check, built from the call's input. Where a
name has to be looked up to give its ARN (a secret's random suffix, a KMS
alias, a role's path), the resolver asks moto. An action whose resource oblako
doesn't model is checked against ``*``, so it needs a policy with
``"Resource": "*"``, as for AWS actions without resource-level permissions.
"""

from __future__ import annotations

import datetime as dt
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from typing import Callable
from urllib.parse import unquote

from .operations import Operation

# IAM action names that differ from the API operation's name
_S3_ACTIONS = {
    "HeadObject": "GetObject",
    "HeadBucket": "ListBucket",
    "ListObjects": "ListBucket",
    "ListObjectsV2": "ListBucket",
    "ListObjectVersions": "ListBucketVersions",
    "ListBuckets": "ListAllMyBuckets",
    "CreateMultipartUpload": "PutObject",
    "UploadPart": "PutObject",
    "CompleteMultipartUpload": "PutObject",
    "AbortMultipartUpload": "AbortMultipartUpload",
    "ListMultipartUploads": "ListBucketMultipartUploads",
    "ListParts": "ListMultipartUploadParts",
    "DeleteObjects": "DeleteObject",
    "CopyObject": "PutObject",
    "UploadPartCopy": "PutObject",
    "GetObjectAttributes": "GetObject",
    "GetBucketLocation": "GetBucketLocation",
    "PutBucketLifecycleConfiguration": "PutLifecycleConfiguration",
    "GetBucketLifecycleConfiguration": "GetLifecycleConfiguration",
}
_ACTION_NAMES = {
    ("lambda", "Invoke"): "InvokeFunction",
    ("lambda", "InvokeWithResponseStream"): "InvokeFunction",
    ("lambda", "InvokeAsync"): "InvokeFunction",
    ("sagemaker-runtime", "InvokeEndpointWithResponseStream"): "InvokeEndpoint",
    (
        "bedrock-runtime",
        "InvokeModelWithResponseStream",
    ): "InvokeModelWithResponseStream",
    ("bedrock-runtime", "Converse"): "InvokeModel",
    ("bedrock-runtime", "ConverseStream"): "InvokeModelWithResponseStream",
}
# IAM's service prefix where it isn't the signing name
_PREFIXES = {"monitoring": "cloudwatch", "airflow": "airflow"}


@dataclass
class Context:
    """Who is calling, from where, in which account and region."""

    account: str
    region: str
    principal_arn: str  # the session's ARN (assumed-role/...)
    role_arn: str
    user_id: str
    source_ip: str
    principal_type: str = "AssumedRole"

    def keys(self) -> dict:
        """Return the global condition keys AWS sets on every request."""
        now = dt.datetime.now(dt.timezone.utc)
        return {
            "aws:PrincipalArn": self.role_arn,
            "aws:PrincipalAccount": self.account,
            "aws:PrincipalType": self.principal_type,
            "aws:userid": self.user_id,
            "aws:SourceIp": self.source_ip,
            "aws:RequestedRegion": self.region,
            "aws:CurrentTime": now.strftime("%Y-%m-%dT%H:%M:%SZ"),
            "aws:EpochTime": str(int(now.timestamp())),
            "aws:SecureTransport": "false",
        }


# resolve(kind, value) -> ARN or None, where kind is "secret", "kms-key" or "role"
Resolver = Callable[[str, str], "str | None"]


def action_name(op: Operation) -> str:
    """Return the IAM action an operation needs, e.g. ``s3:ListBucket``."""
    prefix = _PREFIXES.get(op.signing_name, op.signing_name)
    if op.service == "s3":
        return f"s3:{_S3_ACTIONS.get(op.name, op.name)}"
    return f"{prefix}:{_ACTION_NAMES.get((op.service, op.name), op.name)}"


def _arn(service: str, ctx: Context, resource: str, regional: bool = True) -> str:
    """Build an ARN in the caller's account."""
    return (
        f"arn:aws:{service}:{ctx.region if regional else ''}:{ctx.account}:{resource}"
    )


def _is_arn(value) -> bool:
    """Whether a value is an ARN."""
    return isinstance(value, str) and value.startswith("arn:")


def _s3(op: Operation, headers, body, ctx) -> list[tuple[str, str]]:
    """Return the S3 permissions a call needs."""
    action = action_name(op)
    bucket, key = op.params.get("Bucket"), op.params.get("Key")
    if op.name == "ListBuckets" or not bucket:
        return [(action, "arn:aws:s3:::*")]
    if op.name == "DeleteObjects":
        keys = []
        try:
            root = ET.fromstring(body or b"<Delete/>")
            keys = [el.text or "" for el in root.iter() if el.tag.endswith("Key")]
        except ET.ParseError:
            pass
        return [(action, f"arn:aws:s3:::{bucket}/{k}") for k in keys] or [
            (action, f"arn:aws:s3:::{bucket}/*")
        ]
    checks = []
    if key is not None:
        checks.append((action, f"arn:aws:s3:::{bucket}/{key}"))
    else:
        checks.append((action, f"arn:aws:s3:::{bucket}"))
    source = (headers.get("x-amz-copy-source") or [None])[0]
    if source and op.name in ("CopyObject", "UploadPartCopy"):
        source = unquote(source.split("?", 1)[0]).lstrip("/")
        checks.append(("s3:GetObject", f"arn:aws:s3:::{source}"))
    return checks


def _s3_keys(op: Operation) -> dict:
    """Return S3's condition keys for a call."""
    keys = {}
    for param, key in (("Prefix", "s3:prefix"), ("Delimiter", "s3:delimiter")):
        if param in op.params:
            keys[key] = op.params[param]
    if "MaxKeys" in op.params:
        keys["s3:max-keys"] = str(op.params["MaxKeys"])
    if "VersionId" in op.params:
        keys["s3:VersionId"] = op.params["VersionId"]
    return keys


def _parameter_arn(name: str, ctx: Context) -> str:
    """Return an SSM parameter's ARN (names with or without a leading slash)."""
    if _is_arn(name):
        return name
    return _arn("ssm", ctx, "parameter/" + name.lstrip("/"))


def _table_arns(op: Operation, ctx: Context) -> list[str]:
    """Return the DynamoDB tables (and indexes) a call touches."""
    params = op.params
    names: list[str] = []
    for key in ("TableName", "TableArn", "ResourceArn", "StreamArn"):
        if isinstance(params.get(key), str):
            names.append(params[key])
    items = params.get("RequestItems")
    if isinstance(items, dict):
        names += list(items)
    for item in params.get("TransactItems") or []:
        if isinstance(item, dict):
            for inner in item.values():
                if isinstance(inner, dict) and inner.get("TableName"):
                    names.append(inner["TableName"])
    arns = []
    for name in dict.fromkeys(names):
        arn = name if _is_arn(name) else _arn("dynamodb", ctx, f"table/{name}")
        if params.get("IndexName") and not _is_arn(name):
            arn += f"/index/{params['IndexName']}"
        arns.append(arn)
    return arns


def _resources(op: Operation, ctx: Context, resolve: Resolver) -> list[str]:
    """Return the resource ARNs a non-S3 call acts on (``*`` if none is modeled)."""
    p = op.params
    s = op.service
    if s == "secretsmanager":
        ids = p.get("SecretIdList") or [p.get("SecretId") or p.get("Name")]
        arns = []
        for secret in ids:
            if not secret:
                continue
            found = resolve("secret", secret)
            arns.append(
                found
                or (
                    secret
                    if _is_arn(secret)
                    else _arn("secretsmanager", ctx, f"secret:{secret}")
                )
            )
        return arns or ["*"]
    if s == "ssm":
        names = p.get("Names") or [p.get("Name") or p.get("Path")]
        return [_parameter_arn(n, ctx) for n in names if n] or ["*"]
    if s in ("dynamodb", "dynamodbstreams"):
        return _table_arns(op, ctx) or ["*"]
    if s == "kms" and p.get("KeyId"):
        return [resolve("kms-key", p["KeyId"]) or _arn("kms", ctx, f"key/{p['KeyId']}")]
    if s == "sqs":
        if p.get("QueueUrl"):
            return [_arn("sqs", ctx, p["QueueUrl"].rstrip("/").rsplit("/", 1)[-1])]
        if p.get("QueueName"):
            return [_arn("sqs", ctx, p["QueueName"])]
    if s == "sns":
        for key in ("TopicArn", "TargetArn", "ResourceArn"):
            if p.get(key):
                return [p[key]]
        if p.get("Name"):
            return [_arn("sns", ctx, p["Name"])]
    if s == "lambda" and p.get("FunctionName"):
        name = p["FunctionName"]
        if _is_arn(name):
            return [name]
        return [_arn("lambda", ctx, f"function:{name}")]
    if s == "iam":
        if p.get("RoleName"):
            return [
                resolve("role", p["RoleName"])
                or _arn("iam", ctx, f"role/{p['RoleName']}", regional=False)
            ]
        if p.get("UserName"):
            return [_arn("iam", ctx, f"user/{p['UserName']}", regional=False)]
        if p.get("PolicyArn"):
            return [p["PolicyArn"]]
        if p.get("InstanceProfileName"):
            return [
                _arn(
                    "iam",
                    ctx,
                    f"instance-profile/{p['InstanceProfileName']}",
                    regional=False,
                )
            ]
        if p.get("OpenIDConnectProviderArn"):
            return [p["OpenIDConnectProviderArn"]]
    if s == "sts" and p.get("RoleArn"):
        return [p["RoleArn"]]
    if s == "logs":
        group = p.get("logGroupIdentifier") or p.get("logGroupName")
        if group:
            return [
                group if _is_arn(group) else _arn("logs", ctx, f"log-group:{group}:*")
            ]
    if s == "eks" and p.get("name"):
        return [_arn("eks", ctx, f"cluster/{p['name']}")]
    if s == "ecr" and p.get("repositoryName"):
        return [_arn("ecr", ctx, f"repository/{p['repositoryName']}")]
    if s == "kinesis":
        if p.get("StreamARN"):
            return [p["StreamARN"]]
        if p.get("StreamName"):
            return [_arn("kinesis", ctx, f"stream/{p['StreamName']}")]
    if s == "firehose" and p.get("DeliveryStreamName"):
        return [_arn("firehose", ctx, f"deliverystream/{p['DeliveryStreamName']}")]
    if s == "glue" and p.get("DatabaseName"):
        db = p["DatabaseName"]
        arns = [_arn("glue", ctx, "catalog"), _arn("glue", ctx, f"database/{db}")]
        table = (
            p.get("TableName") or p.get("Name")
            if op.name.endswith("Table")
            else p.get("TableName")
        )
        if table:
            arns.append(_arn("glue", ctx, f"table/{db}/{table}"))
        return arns
    if s == "athena":
        return [_arn("athena", ctx, f"workgroup/{p.get('WorkGroup') or 'primary'}")]
    if s == "bedrock-runtime" and p.get("modelId"):
        model = p["modelId"]
        return [
            model
            if _is_arn(model)
            else f"arn:aws:bedrock:{ctx.region}::foundation-model/{model}"
        ]
    # anything else: the ARN it names, if any
    arns = [v for k, v in p.items() if _is_arn(v) and k.lower().endswith("arn")]
    return arns or ["*"]


def checks(
    op: Operation,
    headers: dict[str, list[str]],
    body: bytes,
    ctx: Context,
    resolve: Resolver,
) -> tuple[list[tuple[str, str]], dict]:
    """Return the (action, resource) pairs a call needs, and its condition keys."""
    keys = ctx.keys()
    if op.service == "s3":
        keys.update(_s3_keys(op))
        return _s3(op, headers, body, ctx), keys
    action = action_name(op)
    return [(action, arn) for arn in _resources(op, ctx, resolve)], keys
