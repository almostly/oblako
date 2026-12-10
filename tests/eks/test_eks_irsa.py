"""EKS on kind with IRSA, end to end: the AWS CLI in a pod gets only its role's access.

Needs Docker, kind, kubectl and moto (``oblako up moto``). Starts the EKS and
IAM gateway engines on their ports, creates a cluster through the EKS API, and
runs ``amazon/aws-cli`` pods under two service accounts annotated with one
role, which trusts only one of them.
"""

from __future__ import annotations

import json
import shutil
import subprocess
import urllib.request
import uuid

import boto3
import pytest

MOTO = "http://localhost:5500"
EKS = "http://localhost:8023"


def _moto_up() -> bool:
    try:
        urllib.request.urlopen(f"{MOTO}/moto-api/", timeout=1)
        return True
    except Exception:
        return False


pytestmark = pytest.mark.skipif(
    not (_moto_up() and shutil.which("kind") and shutil.which("kubectl")),
    reason="needs moto on :5500, kind and kubectl",
)


def _client(service, endpoint):
    return boto3.client(
        service,
        endpoint_url=endpoint,
        region_name="us-east-1",
        aws_access_key_id="test",
        aws_secret_access_key="test",
    )


@pytest.fixture(scope="module", params=["eks", "local"])
def cluster(request):
    """A kind-backed EKS cluster, deleted afterwards: once with an issuer in EKS's
    form, once with one oblako serves (the ``oblako:oidc-issuer`` tag)."""
    from oblako.engines import host

    host.start("iam-gateway")
    host.start("eks")
    eks = _client("eks", EKS)
    name = f"irsa-{uuid.uuid4().hex[:6]}"
    created = eks.create_cluster(
        name=name,
        roleArn="arn:aws:iam::123456789012:role/eks",
        resourcesVpcConfig={},
        tags={"oblako:oidc-issuer": request.param},
    )["cluster"]
    assert created["status"] == "CREATING"
    eks.get_waiter("cluster_active").wait(
        name=name, WaiterConfig={"Delay": 5, "MaxAttempts": 60}
    )
    yield eks.describe_cluster(name=name)["cluster"]
    eks.delete_cluster(name=name)


def _kubectl(cluster_name: str, *args, **kw):
    from oblako.engines.eks_control import clusters

    kubeconfig = clusters.load(cluster_name).kubeconfig
    return subprocess.run(
        ["kubectl", "--kubeconfig", str(kubeconfig), *args],
        capture_output=True,
        text=True,
        check=False,
        **kw,
    )


def test_cluster_reports_the_real_endpoint_and_issuer(cluster):
    assert cluster["status"] == "ACTIVE"
    assert cluster["endpoint"].startswith("https://127.0.0.1:")
    issuer = cluster["identity"]["oidc"]["issuer"]
    if cluster["tags"].get("oblako:oidc-issuer") == "local":
        assert issuer.startswith("https://localhost:8024/id/")
    else:
        assert issuer.startswith("https://oidc.eks.us-east-1.amazonaws.com/id/")
    nodes = _kubectl(cluster["name"], "get", "nodes", "-o", "name").stdout
    assert "control-plane" in nodes


def test_local_issuer_is_fetchable_over_verified_https(cluster):
    if cluster["tags"].get("oblako:oidc-issuer") != "local":
        pytest.skip("only a local issuer is served")
    import httpx

    from oblako.engines.eks_control import webhook

    issuer = cluster["identity"]["oidc"]["issuer"]
    ca = str(webhook.tls_dir() / "ca.crt")
    doc = httpx.get(f"{issuer}/.well-known/openid-configuration", verify=ca).json()
    assert doc["issuer"] == issuer
    keys = httpx.get(doc["jwks_uri"], verify=ca).json()["keys"]
    assert keys and keys[0]["alg"] == "RS256"


@pytest.fixture
def aws_state():
    """Moto clients; the test's role, secrets and provider are removed after it."""
    iam, sm = _client("iam", MOTO), _client("secretsmanager", MOTO)
    made = {"roles": [], "secrets": [], "providers": []}
    yield iam, sm, made
    for role in made["roles"]:
        for policy in iam.list_role_policies(RoleName=role)["PolicyNames"]:
            iam.delete_role_policy(RoleName=role, PolicyName=policy)
        iam.delete_role(RoleName=role)
    for secret in made["secrets"]:
        sm.delete_secret(SecretId=secret, ForceDeleteWithoutRecovery=True)
    for provider in made["providers"]:
        iam.delete_open_id_connect_provider(OpenIDConnectProviderArn=provider)


def test_pods_get_only_their_roles_access(cluster, aws_state):
    n = uuid.uuid4().hex[:6]
    iam, sm, made = aws_state
    issuer = cluster["identity"]["oidc"]["issuer"]
    host_path = issuer.removeprefix("https://")
    provider = iam.create_open_id_connect_provider(
        Url=issuer, ClientIDList=["sts.amazonaws.com"], ThumbprintList=["0" * 40]
    )["OpenIDConnectProviderArn"]
    made["providers"].append(provider)
    for secret, value in ((f"app/{n}/db", "readable"), (f"ops/{n}/root", "hidden")):
        made["secrets"].append(sm.create_secret(Name=secret, SecretString=value)["ARN"])
    trust = {
        "Version": "2012-10-17",
        "Statement": [
            {
                "Effect": "Allow",
                "Principal": {"Federated": provider},
                "Action": "sts:AssumeRoleWithWebIdentity",
                "Condition": {
                    "StringEquals": {
                        f"{host_path}:sub": "system:serviceaccount:app:reader",
                        f"{host_path}:aud": "sts.amazonaws.com",
                    }
                },
            }
        ],
    }
    role = iam.create_role(
        RoleName=f"reader-{n}", AssumeRolePolicyDocument=json.dumps(trust)
    )["Role"]["Arn"]
    made["roles"].append(f"reader-{n}")
    iam.put_role_policy(
        RoleName=f"reader-{n}",
        PolicyName="read",
        PolicyDocument=json.dumps(
            {
                "Version": "2012-10-17",
                "Statement": [
                    {
                        "Effect": "Allow",
                        "Action": "secretsmanager:GetSecretValue",
                        "Resource": f"arn:aws:secretsmanager:*:*:secret:app/{n}/*",
                    }
                ],
            }
        ),
    )
    name = cluster["name"]
    _kubectl(name, "create", "namespace", "app")
    script = (
        "aws sts get-caller-identity --query Arn --output text; "
        f"aws secretsmanager get-secret-value --secret-id app/{n}/db "
        "--query SecretString --output text; "
        f"aws secretsmanager get-secret-value --secret-id ops/{n}/root "
        "--query SecretString --output text; true"
    )
    for sa in ("reader", "writer"):
        _kubectl(name, "create", "serviceaccount", sa, "-n", "app")
        _kubectl(
            name,
            "annotate",
            "serviceaccount",
            sa,
            "-n",
            "app",
            f"eks.amazonaws.com/role-arn={role}",
        )
        pod = {
            "apiVersion": "v1",
            "kind": "Pod",
            "metadata": {"name": f"cli-{sa}", "namespace": "app"},
            "spec": {
                "serviceAccountName": sa,
                "restartPolicy": "Never",
                "containers": [
                    {
                        "name": "cli",
                        "image": "amazon/aws-cli:latest",
                        "command": ["sh", "-c", script],
                    }
                ],
            },
        }
        _kubectl(name, "apply", "-f", "-", input=json.dumps(pod))
    logs = {}
    for sa in ("reader", "writer"):
        _kubectl(
            name,
            "wait",
            "--for=jsonpath={.status.phase}=Succeeded",
            f"pod/cli-{sa}",
            "-n",
            "app",
            "--timeout=300s",
        )
        logs[sa] = _kubectl(name, "logs", f"cli-{sa}", "-n", "app").stdout

    reader = logs["reader"]
    assert f":assumed-role/reader-{n}/" in reader
    assert "readable" in reader
    assert "hidden" not in reader
    assert "AccessDeniedException" in reader
    writer = logs["writer"]
    assert "AssumeRoleWithWebIdentity" in writer and "AccessDenied" in writer
    assert "readable" not in writer
