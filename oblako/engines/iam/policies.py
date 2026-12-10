"""Read a principal's identity policies from moto: managed and inline statements."""

from __future__ import annotations

import json
from urllib.parse import unquote


def statements_of(document) -> list:
    """Return a policy document's statements as a list (documents may be JSON text)."""
    if isinstance(document, str):
        try:
            document = json.loads(unquote(document))
        except ValueError:
            return []
    if isinstance(document, dict):
        stmts = document.get("Statement", [])
        return stmts if isinstance(stmts, list) else [stmts]
    return []


def gather_statements(iam, principal_arn: str) -> list:
    """Collect all identity-policy statements (managed + inline) for a user or role ARN.

    ``iam`` is a boto3 IAM client on moto. A role session's ARN
    (``arn:aws:sts::...:assumed-role/ROLE/SESSION``) reads the role's policies.
    """
    if ":assumed-role/" in principal_arn:
        name = principal_arn.split(":assumed-role/", 1)[1].split("/", 1)[0]
        is_role = True
    else:
        name = principal_arn.rsplit("/", 1)[-1]
        is_role = ":role/" in principal_arn
    if is_role:
        attached = iam.list_attached_role_policies(RoleName=name)["AttachedPolicies"]
        inline = [
            iam.get_role_policy(RoleName=name, PolicyName=p)["PolicyDocument"]
            for p in iam.list_role_policies(RoleName=name)["PolicyNames"]
        ]
    else:
        attached = iam.list_attached_user_policies(UserName=name)["AttachedPolicies"]
        inline = [
            iam.get_user_policy(UserName=name, PolicyName=p)["PolicyDocument"]
            for p in iam.list_user_policies(UserName=name)["PolicyNames"]
        ]
    statements: list = []
    for ap in attached:
        policy = iam.get_policy(PolicyArn=ap["PolicyArn"])["Policy"]
        version = iam.get_policy_version(
            PolicyArn=ap["PolicyArn"], VersionId=policy["DefaultVersionId"]
        )["PolicyVersion"]
        statements += statements_of(version["Document"])
    for doc in inline:
        statements += statements_of(doc)
    return statements
