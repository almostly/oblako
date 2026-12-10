"""Karpenter on a kind-backed EKS cluster: it launches nodes and takes them away.

Opt in with ``OBLAKO_TEST_KARPENTER=1``: it pulls Karpenter's chart (rendered by
``alpine/helm`` in Docker) and image. Needs Docker, kind, kubectl and moto.
Follows Karpenter's getting-started guide against oblako: an IAM OIDC provider
and controller role for IRSA, a node role, discovery tags on moto's subnets and
security group, a managed node group for the controller, then an EC2NodeClass
and NodePool. A deployment that fits nowhere gets a Karpenter node; scaled to
zero, consolidation terminates the instance and its node goes.
"""

from __future__ import annotations

import json
import os
import platform
import shutil
import subprocess
import time
import uuid

import pytest

from tests.eks.test_eks_irsa import EKS, MOTO, _client, _moto_up

CHART_VERSION = "1.15.4"
ACCOUNT = "123456789012"
pytestmark = pytest.mark.skipif(
    os.environ.get("OBLAKO_TEST_KARPENTER") != "1"
    or not (_moto_up() and shutil.which("kind") and shutil.which("kubectl")),
    reason="opt in with OBLAKO_TEST_KARPENTER=1; needs moto, kind, kubectl",
)
ARCH = "arm64" if platform.machine() in ("arm64", "aarch64") else "amd64"
FAMILIES = ["m7g", "c7g"] if ARCH == "arm64" else ["m7i", "c7i"]


def _kubectl(kubeconfig, *args, stdin=None):
    return subprocess.run(
        ["kubectl", "--kubeconfig", str(kubeconfig), *args],
        input=stdin,
        capture_output=True,
        text=True,
        check=False,
    )


def _wait(predicate, timeout):
    deadline = time.time() + timeout
    while time.time() < deadline:
        if predicate():
            return True
        time.sleep(5)
    return bool(predicate())


@pytest.fixture(scope="module")
def setup():
    from oblako.engines import host
    from oblako.engines.eks_control import clusters

    host.start("iam-gateway")
    host.start("eks")
    eks, iam, ec2 = _client("eks", EKS), _client("iam", MOTO), _client("ec2", MOTO)
    name = f"karp-{uuid.uuid4().hex[:6]}"
    cluster = eks.create_cluster(
        name=name, roleArn=f"arn:aws:iam::{ACCOUNT}:role/eks", resourcesVpcConfig={}
    )["cluster"]
    eks.get_waiter("cluster_active").wait(
        name=name, WaiterConfig={"Delay": 5, "MaxAttempts": 60}
    )
    cluster = eks.describe_cluster(name=name)["cluster"]
    kubeconfig = clusters.load(name).kubeconfig
    issuer = cluster["identity"]["oidc"]["issuer"]
    host_path = issuer.removeprefix("https://")
    provider = iam.create_open_id_connect_provider(
        Url=issuer, ClientIDList=["sts.amazonaws.com"], ThumbprintList=["0" * 40]
    )["OpenIDConnectProviderArn"]
    controller, node_role = f"KarpenterController-{name}", f"KarpenterNode-{name}"
    iam.create_role(
        RoleName=controller,
        AssumeRolePolicyDocument=json.dumps(
            {
                "Version": "2012-10-17",
                "Statement": [
                    {
                        "Effect": "Allow",
                        "Principal": {"Federated": provider},
                        "Action": "sts:AssumeRoleWithWebIdentity",
                        "Condition": {
                            "StringEquals": {
                                f"{host_path}:aud": "sts.amazonaws.com",
                                f"{host_path}:sub": "system:serviceaccount:"
                                "kube-system:karpenter",
                            }
                        },
                    }
                ],
            }
        ),
    )
    iam.put_role_policy(
        RoleName=controller,
        PolicyName="karpenter",
        PolicyDocument=json.dumps(
            {
                "Version": "2012-10-17",
                "Statement": [
                    {
                        "Effect": "Allow",
                        "Action": [
                            "ec2:*",
                            "iam:*InstanceProfile*",
                            "iam:PassRole",
                            "ssm:GetParameter",
                            "pricing:GetProducts",
                            "eks:DescribeCluster",
                        ],
                        "Resource": "*",
                    }
                ],
            }
        ),
    )
    iam.create_role(
        RoleName=node_role,
        AssumeRolePolicyDocument=json.dumps(
            {
                "Version": "2012-10-17",
                "Statement": [
                    {
                        "Effect": "Allow",
                        "Principal": {"Service": "ec2.amazonaws.com"},
                        "Action": "sts:AssumeRole",
                    }
                ],
            }
        ),
    )
    arch = "arm64" if ARCH == "arm64" else "x86_64"
    image = next(
        i["ImageId"]
        for i in ec2.describe_images(Owners=["amazon"])["Images"]
        if i.get("Architecture") == arch
    )
    tagged = [s["SubnetId"] for s in ec2.describe_subnets()["Subnets"]]
    tagged += [
        ec2.describe_security_groups(
            Filters=[{"Name": "group-name", "Values": ["default"]}]
        )["SecurityGroups"][0]["GroupId"]
    ]
    discovery = [{"Key": "karpenter.sh/discovery", "Value": name}]
    ec2.create_tags(Resources=tagged, Tags=discovery)
    # the controller runs on a managed node group, as on EKS
    eks.create_nodegroup(
        clusterName=name,
        nodegroupName="system",
        nodeRole=f"arn:aws:iam::{ACCOUNT}:role/{node_role}",
        subnets=[],
        scalingConfig={"minSize": 1, "maxSize": 1, "desiredSize": 1},
    )
    rendered = subprocess.run(
        [
            "docker",
            "run",
            "--rm",
            "alpine/helm:3",
            "template",
            "karpenter",
            "oci://public.ecr.aws/karpenter/karpenter",
            "--version",
            CHART_VERSION,
            "--namespace",
            "kube-system",
            "--include-crds",
            "--set",
            f"settings.clusterName={name}",
            "--set",
            f"settings.clusterEndpoint={cluster['endpoint']}",
            "--set",
            "settings.isolatedVPC=true",
            "--set",
            "replicas=1",
            "--set",
            "serviceAccount.annotations.eks\\.amazonaws\\.com/role-arn="
            f"arn:aws:iam::{ACCOUNT}:role/{controller}",
            "--set",
            "controller.resources.requests.cpu=100m",
            "--set",
            "controller.resources.requests.memory=256Mi",
        ],
        capture_output=True,
        text=True,
        check=True,
    ).stdout
    applied = _kubectl(kubeconfig, "apply", "--server-side", "-f", "-", stdin=rendered)
    assert applied.returncode == 0, applied.stderr
    yield name, kubeconfig, image, node_role
    eks.delete_nodegroup(clusterName=name, nodegroupName="system")
    eks.delete_cluster(name=name)
    ec2.delete_tags(Resources=tagged, Tags=discovery)
    iam.delete_role_policy(RoleName=controller, PolicyName="karpenter")
    for role in (controller, node_role):
        for profile in iam.list_instance_profiles_for_role(RoleName=role)[
            "InstanceProfiles"
        ]:
            iam.remove_role_from_instance_profile(
                InstanceProfileName=profile["InstanceProfileName"], RoleName=role
            )
            iam.delete_instance_profile(
                InstanceProfileName=profile["InstanceProfileName"]
            )
        iam.delete_role(RoleName=role)
    iam.delete_open_id_connect_provider(OpenIDConnectProviderArn=provider)


def test_karpenter_provisions_and_consolidates(setup):
    name, kubeconfig, image, node_role = setup
    rollout = _kubectl(
        kubeconfig,
        "-n",
        "kube-system",
        "rollout",
        "status",
        "deploy/karpenter",
        "--timeout=300s",
    )
    assert rollout.returncode == 0, rollout.stderr
    pool = f"""
apiVersion: karpenter.k8s.aws/v1
kind: EC2NodeClass
metadata: {{name: default}}
spec:
  amiFamily: AL2023
  amiSelectorTerms: [{{id: {image}}}]
  role: {node_role}
  subnetSelectorTerms: [{{tags: {{karpenter.sh/discovery: {name}}}}}]
  securityGroupSelectorTerms: [{{tags: {{karpenter.sh/discovery: {name}}}}}]
---
apiVersion: karpenter.sh/v1
kind: NodePool
metadata: {{name: default}}
spec:
  template:
    spec:
      nodeClassRef: {{group: karpenter.k8s.aws, kind: EC2NodeClass, name: default}}
      requirements:
      - {{key: kubernetes.io/arch, operator: In, values: [{ARCH}]}}
      - {{key: karpenter.sh/capacity-type, operator: In, values: [on-demand]}}
      - {{key: karpenter.k8s.aws/instance-family, operator: In, values: {FAMILIES}}}
  limits: {{cpu: "32"}}
  disruption: {{consolidationPolicy: WhenEmptyOrUnderutilized, consolidateAfter: 10s}}
"""
    assert _kubectl(kubeconfig, "apply", "-f", "-", stdin=pool).returncode == 0
    workload = """
apiVersion: apps/v1
kind: Deployment
metadata: {name: inflate}
spec:
  replicas: 3
  selector: {matchLabels: {app: inflate}}
  template:
    metadata: {labels: {app: inflate}}
    spec:
      nodeSelector: {karpenter.sh/nodepool: default}
      containers:
      - name: pause
        image: registry.k8s.io/pause:3.10
        resources: {requests: {cpu: "1"}}
"""
    assert _kubectl(kubeconfig, "apply", "-f", "-", stdin=workload).returncode == 0

    def ready_replicas():
        out = _kubectl(
            kubeconfig,
            "get",
            "deploy",
            "inflate",
            "-o",
            "jsonpath={.status.readyReplicas}",
        ).stdout
        return out == "3"

    assert _wait(ready_replicas, 300), _kubectl(
        kubeconfig, "get", "nodeclaims,pods", "-o", "wide"
    ).stdout
    claims = json.loads(_kubectl(kubeconfig, "get", "nodeclaims", "-o", "json").stdout)
    assert claims["items"], "no NodeClaim"
    claim = claims["items"][0]
    assert claim["status"]["providerID"].startswith("aws:///")
    family = claim["metadata"]["labels"]["karpenter.k8s.aws/instance-family"]
    assert family in FAMILIES
    # no drift loop: the node it launched is still the one serving after a while
    time.sleep(60)
    later = json.loads(_kubectl(kubeconfig, "get", "nodeclaims", "-o", "json").stdout)
    assert [c["metadata"]["name"] for c in later["items"]] == [
        claim["metadata"]["name"]
    ]
    _kubectl(kubeconfig, "scale", "deploy", "inflate", "--replicas=0")

    def consolidated():
        out = _kubectl(
            kubeconfig, "get", "nodes", "-l", "karpenter.sh/nodepool", "-o", "name"
        ).stdout
        return out.strip() == ""

    assert _wait(consolidated, 300)
