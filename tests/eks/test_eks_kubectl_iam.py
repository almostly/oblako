"""kubectl signs in to a kind-backed EKS cluster with IAM, end to end.

Needs Docker, kind, kubectl and moto (``oblako up moto``). Creates a cluster
with access entries, mints role sessions as the IAM gateway's STS does, and
sends kubectl ``aws eks get-token`` tokens built from them: the API server asks
oblako's authenticator who they are, and RBAC does the rest.
"""

from __future__ import annotations

import base64
import shutil
import subprocess
import uuid

import boto3
import pytest

from tests.eks.test_eks_irsa import EKS, _client, _moto_up

pytestmark = pytest.mark.skipif(
    not (_moto_up() and shutil.which("kind") and shutil.which("kubectl")),
    reason="needs moto on :5500, kind and kubectl",
)
ACCOUNT = "123456789012"


@pytest.fixture(scope="module")
def cluster(tmp_path_factory):
    from oblako.engines import host

    host.start("iam-gateway")
    host.start("eks")
    eks = _client("eks", EKS)
    name = f"kauth-{uuid.uuid4().hex[:6]}"
    eks.create_cluster(
        name=name,
        roleArn=f"arn:aws:iam::{ACCOUNT}:role/eks",
        resourcesVpcConfig={},
        accessConfig={"authenticationMode": "API"},
    )
    eks.get_waiter("cluster_active").wait(
        name=name, WaiterConfig={"Delay": 5, "MaxAttempts": 60}
    )
    found = eks.describe_cluster(name=name)["cluster"]
    ca = tmp_path_factory.mktemp("kauth") / "ca.crt"
    ca.write_bytes(base64.b64decode(found["certificateAuthority"]["data"]))
    found["ca_file"] = str(ca)
    yield found
    eks.delete_cluster(name=name)


def _session(role: str):
    from oblako.engines.iam import sessions

    return sessions.mint(
        role_arn=f"arn:aws:iam::{ACCOUNT}:role/{role}",
        role_id="AROA" + uuid.uuid4().hex[:16].upper(),
        session_name="alice",
        duration=900,
        source="assume-role",
    )


def _token(cluster_name: str, session) -> str:
    """A token as `aws eks get-token` makes it, for this session's keys."""
    sts = boto3.client(
        "sts",
        region_name="us-east-1",
        endpoint_url="http://localhost:8019",
        aws_access_key_id=session.access_key_id,
        aws_secret_access_key=session.secret_access_key,
        aws_session_token=session.session_token,
    )
    sts.meta.events.register(
        "before-sign.sts.GetCallerIdentity",
        lambda request, **_: request.headers.__setitem__("x-k8s-aws-id", cluster_name),
    )
    url = sts.generate_presigned_url(
        "get_caller_identity", Params={}, ExpiresIn=60, HttpMethod="GET"
    )
    return "k8s-aws-v1." + base64.urlsafe_b64encode(url.encode()).decode().rstrip("=")


def _kubectl(cluster, token: str, *args):
    return subprocess.run(
        [
            "kubectl",
            "--kubeconfig=/dev/null",
            f"--server={cluster['endpoint']}",
            f"--certificate-authority={cluster['ca_file']}",
            f"--token={token}",
            *args,
        ],
        capture_output=True,
        text=True,
        check=False,
    )


def test_access_entry_signs_in_with_its_policy(cluster):
    eks = _client("eks", EKS)
    role = f"kauth-{uuid.uuid4().hex[:6]}"
    principal = f"arn:aws:iam::{ACCOUNT}:role/{role}"
    eks.create_access_entry(clusterName=cluster["name"], principalArn=principal)
    eks.associate_access_policy(
        clusterName=cluster["name"],
        principalArn=principal,
        policyArn="arn:aws:eks::aws:cluster-access-policy/AmazonEKSViewPolicy",
        accessScope={"type": "namespace", "namespaces": ["default"]},
    )
    token = _token(cluster["name"], _session(role))
    who = _kubectl(
        cluster, token, "auth", "whoami", "-o", "jsonpath={.status.userInfo.username}"
    )
    assert who.stdout == f"arn:aws:sts::{ACCOUNT}:assumed-role/{role}/alice", who.stderr
    # bindings are applied in the background: wait for the view policy
    for _ in range(30):
        listed = _kubectl(cluster, token, "get", "pods", "-n", "default")
        if listed.returncode == 0:
            break
        subprocess.run(["sleep", "1"], check=False)
    assert listed.returncode == 0, listed.stderr
    denied = _kubectl(cluster, token, "get", "pods", "-n", "kube-system")
    assert "Forbidden" in denied.stderr
    denied = _kubectl(cluster, token, "create", "configmap", "x", "-n", "default")
    assert "forbidden" in denied.stderr


def test_unmapped_role_and_forged_tokens_are_unauthorized(cluster):
    token = _token(cluster["name"], _session(f"none-{uuid.uuid4().hex[:6]}"))
    assert "Unauthorized" in _kubectl(cluster, token, "get", "pods").stderr
    other = _token("another-cluster", _session("x"))
    assert "Unauthorized" in _kubectl(cluster, other, "get", "pods").stderr
    assert "Unauthorized" in _kubectl(cluster, "k8s-aws-v1.Zm9v", "get", "pods").stderr
