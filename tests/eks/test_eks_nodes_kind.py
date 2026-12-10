"""EC2 instances join a kind-backed EKS cluster as nodes, end to end.

Needs Docker, kind, kubectl and moto (``oblako up moto``). A managed node group
gets its nodes and loses them when scaled to zero; an instance from
``CreateFleet`` with Karpenter-style user data joins with its labels and taint.
"""

from __future__ import annotations

import base64
import json
import shutil
import subprocess
import time
import uuid

import pytest

from tests.eks.test_eks_irsa import EKS, MOTO, _client, _moto_up

pytestmark = pytest.mark.skipif(
    not (_moto_up() and shutil.which("kind") and shutil.which("kubectl")),
    reason="needs moto on :5500, kind and kubectl",
)


@pytest.fixture(scope="module")
def cluster():
    from oblako.engines import host

    host.start("eks")
    eks = _client("eks", EKS)
    name = f"nodes-{uuid.uuid4().hex[:6]}"
    eks.create_cluster(
        name=name, roleArn="arn:aws:iam::123456789012:role/eks", resourcesVpcConfig={}
    )
    eks.get_waiter("cluster_active").wait(
        name=name, WaiterConfig={"Delay": 5, "MaxAttempts": 60}
    )
    yield name
    eks.delete_cluster(name=name)


def _nodes(cluster_name: str, selector: str) -> list[dict]:
    from oblako.engines.eks_control import clusters

    done = subprocess.run(
        [
            "kubectl",
            "--kubeconfig",
            str(clusters.load(cluster_name).kubeconfig),
            "get",
            "nodes",
            "-l",
            selector,
            "-o",
            "json",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    return json.loads(done.stdout or "{}").get("items", [])


def _ready(node: dict) -> bool:
    return any(
        c["type"] == "Ready" and c["status"] == "True"
        for c in node["status"].get("conditions", [])
    )


def _wait(predicate, timeout=180):
    deadline = time.time() + timeout
    while time.time() < deadline:
        found = predicate()
        if found:
            return found
        time.sleep(3)
    return predicate()


def test_node_group_scales_real_nodes(cluster):
    eks = _client("eks", EKS)
    eks.create_nodegroup(
        clusterName=cluster,
        nodegroupName="ng1",
        nodeRole="arn:aws:iam::123456789012:role/node",
        subnets=["subnet-none"],
        labels={"team": "data"},
        taints=[{"key": "dedicated", "value": "data", "effect": "NO_SCHEDULE"}],
        scalingConfig={"minSize": 0, "maxSize": 2, "desiredSize": 1},
    )
    selector = "eks.amazonaws.com/nodegroup=ng1"
    found = _wait(lambda: [n for n in _nodes(cluster, selector) if _ready(n)])
    assert len(found) == 1, "the node group's node never became Ready"
    node = found[0]
    assert node["spec"]["providerID"].startswith("aws:///")
    assert node["metadata"]["labels"]["team"] == "data"
    assert node["metadata"]["labels"]["node.kubernetes.io/instance-type"] == "t3.medium"
    assert {"key": "dedicated", "value": "data", "effect": "NoSchedule"} in node[
        "spec"
    ]["taints"]
    eks.update_nodegroup_config(
        clusterName=cluster,
        nodegroupName="ng1",
        scalingConfig={"minSize": 0, "maxSize": 2, "desiredSize": 0},
    )
    assert _wait(lambda: not _nodes(cluster, selector) or None, timeout=90)
    eks.delete_nodegroup(clusterName=cluster, nodegroupName="ng1")


def test_fleet_instance_joins_with_karpenter_user_data(cluster):
    from tests.eks.test_eks_nodes import KARPENTER_USER_DATA

    ec2 = _client("ec2", MOTO)
    image = ec2.describe_images(Owners=["amazon"])["Images"][0]["ImageId"]
    template = f"karpenter-{uuid.uuid4().hex[:6]}"
    ec2.create_launch_template(
        LaunchTemplateName=template,
        LaunchTemplateData={
            "ImageId": image,
            "UserData": base64.b64encode(KARPENTER_USER_DATA.encode()).decode(),
        },
    )
    subnet = ec2.describe_subnets()["Subnets"][0]
    fleet = ec2.create_fleet(
        Type="instant",
        TargetCapacitySpecification={
            "TotalTargetCapacity": 1,
            "DefaultTargetCapacityType": "on-demand",
        },
        LaunchTemplateConfigs=[
            {
                "LaunchTemplateSpecification": {
                    "LaunchTemplateName": template,
                    "Version": "$Latest",
                },
                "Overrides": [
                    {
                        "InstanceType": "m7g.large",
                        "SubnetId": subnet["SubnetId"],
                        "AvailabilityZone": subnet["AvailabilityZone"],
                    }
                ],
            }
        ],
        TagSpecifications=[
            {
                "ResourceType": "instance",
                "Tags": [{"Key": f"kubernetes.io/cluster/{cluster}", "Value": "owned"}],
            }
        ],
    )
    instance_id = fleet["Instances"][0]["InstanceIds"][0]
    try:
        selector = "karpenter.sh/nodepool=default"
        found = _wait(lambda: [n for n in _nodes(cluster, selector) if _ready(n)])
        assert found, "the fleet's instance never joined"
        node = found[0]
        assert node["spec"]["providerID"].endswith("/" + instance_id)
        assert (
            node["metadata"]["labels"]["node.kubernetes.io/instance-type"]
            == "m7g.large"
        )
        taints = {t["key"] for t in node["spec"].get("taints", [])}
        assert "karpenter.sh/unregistered" in taints
    finally:
        ec2.terminate_instances(InstanceIds=[instance_id])
        ec2.delete_launch_template(LaunchTemplateName=template)
    assert _wait(lambda: not _nodes(cluster, "karpenter.sh/nodepool") or None, 90)
