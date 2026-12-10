"""EC2 instances as EKS nodes: user data, join configuration, the reconciler."""

from __future__ import annotations

import pytest

from oblako.engines.eks_control import clusters, nodes

KARPENTER_USER_DATA = """MIME-Version: 1.0
Content-Type: multipart/mixed; boundary="//"

--//
Content-Type: application/node.eks.aws

# Karpenter Generated NodeConfig
apiVersion: node.eks.aws/v1alpha1
kind: NodeConfig
metadata: {}
spec:
  cluster:
    name: demo
  kubelet:
    config:
      maxPods: 58
      registerWithTaints:
      - effect: NoExecute
        key: karpenter.sh/unregistered
    flags:
    - --node-labels="karpenter.sh/capacity-type=on-demand,karpenter.sh/nodepool=default"

--//--
"""


@pytest.fixture
def cluster(tmp_path, monkeypatch):
    monkeypatch.setenv("OBLAKO_EKS_DIR", str(tmp_path))
    c = clusters.Cluster(name="demo", region="us-east-1", issuer="https://x/id/1")
    c.status = "ACTIVE"
    c.save()
    c.kubeconfig.write_text("{}")
    return c


INSTANCE = {
    "InstanceId": "i-0abc",
    "InstanceType": "m7g.large",
    "PrivateDnsName": "ip-10-0-0-5.ec2.internal",
    "Placement": {"AvailabilityZone": "us-east-1b"},
    "State": {"Name": "running"},
}


def test_karpenter_node_config_gives_labels_and_the_unregistered_taint():
    labels, taints = nodes.kubelet_flags(KARPENTER_USER_DATA)
    assert labels == {
        "karpenter.sh/capacity-type": "on-demand",
        "karpenter.sh/nodepool": "default",
    }
    assert taints == ["karpenter.sh/unregistered:NoExecute"]


def test_bootstrap_sh_extra_args():
    data = (
        "#!/bin/bash\n/etc/eks/bootstrap.sh demo --kubelet-extra-args "
        "'--node-labels=team=a,tier=web --register-with-taints=dedicated=a:NoSchedule'"
    )
    assert nodes.kubelet_flags(data) == (
        {"team": "a", "tier": "web"},
        ["dedicated=a:NoSchedule"],
    )
    assert nodes.kubelet_flags("") == ({}, [])


def test_join_configuration_names_the_instance(cluster):
    config = nodes.join_configuration(
        cluster, INSTANCE, KARPENTER_USER_DATA, "abc.def", "sha256:00"
    )
    registration = config["nodeRegistration"]
    assert registration["name"] == "ip-10-0-0-5.ec2.internal"
    args = {a["name"]: a["value"] for a in registration["kubeletExtraArgs"]}
    assert args["provider-id"] == "aws:///us-east-1b/i-0abc"
    labels = dict(pair.split("=", 1) for pair in args["node-labels"].split(","))
    assert labels["node.kubernetes.io/instance-type"] == "m7g.large"
    assert labels["topology.kubernetes.io/zone"] == "us-east-1b"
    assert labels["topology.kubernetes.io/region"] == "us-east-1"
    assert labels["karpenter.sh/nodepool"] == "default"
    assert args["register-with-taints"] == "karpenter.sh/unregistered:NoExecute"
    discovery = config["discovery"]["bootstrapToken"]
    assert discovery["apiServerEndpoint"] == "oblako-eks-demo-control-plane:6443"


def test_nodegroup_user_data_carries_its_labels_and_taints(cluster):
    data = nodes.nodegroup_user_data(
        cluster,
        {
            "nodegroupName": "ng1",
            "capacityType": "SPOT",
            "labels": {"team": "data"},
            "taints": [{"key": "dedicated", "value": "data", "effect": "NO_EXECUTE"}],
        },
    )
    labels, taints = nodes.kubelet_flags(data)
    assert labels == {
        "eks.amazonaws.com/nodegroup": "ng1",
        "eks.amazonaws.com/capacityType": "SPOT",
        "team": "data",
    }
    assert taints == ["dedicated=data:NoExecute"]


def test_complete_instance_copies_interface_groups(cluster, monkeypatch):
    calls = []

    class EC2:
        def modify_instance_attribute(self, **kw):
            calls.append(kw)

    monkeypatch.setattr(nodes, "_ec2", lambda region: EC2())
    nodes.complete_instance(
        cluster,
        {
            "InstanceId": "i-1",
            "SecurityGroups": [],
            "NetworkInterfaces": [
                {"Groups": [{"GroupId": "sg-2"}, {"GroupId": "sg-1"}]}
            ],
        },
    )
    assert calls == [{"InstanceId": "i-1", "Groups": ["sg-1", "sg-2"]}]
    nodes.complete_instance(
        cluster, {"InstanceId": "i-1", "SecurityGroups": [{"GroupId": "sg-1"}]}
    )
    assert len(calls) == 1


def test_reconcile_launches_stops_and_removes(cluster, monkeypatch):
    def instance(iid, state):
        return {**INSTANCE, "InstanceId": iid, "State": {"Name": state}}

    monkeypatch.setattr(
        nodes,
        "instances",
        lambda c: [
            instance("i-new", "running"),
            instance("i-up", "running"),
            instance("i-down", "stopped"),
            instance("i-dead", "terminated"),
        ],
    )
    monkeypatch.setattr(
        nodes,
        "containers",
        lambda c: {
            "i-up": {"name": "c-up", "running": True},
            "i-down": {"name": "c-down", "running": True},
            "i-dead": {"name": "c-dead", "running": True},
            "i-orphan": {"name": "c-orphan", "running": True},
        },
    )
    docker, work = [], []
    monkeypatch.setattr(nodes, "_docker", lambda *a, **k: docker.append(a))
    monkeypatch.setattr(
        nodes, "_in_background", lambda iid, fn, *args: work.append((fn.__name__, iid))
    )
    nodes.reconcile(cluster)
    assert ("stop", "c-down") in docker
    assert sorted(work) == [
        ("launch", "i-new"),
        ("remove", "i-dead"),
        ("remove", "i-orphan"),
    ]


def test_reconcile_waits_for_an_active_cluster(cluster, monkeypatch):
    cluster.status = "CREATING"
    monkeypatch.setattr(nodes, "instances", lambda c: pytest.fail("looked at EC2"))
    nodes.reconcile(cluster)


def test_failed_launch_backs_off(monkeypatch):
    import threading

    done = threading.Event()

    def boom():
        done.set()
        raise RuntimeError("docker run failed")

    nodes._failures.pop("i-x", None)
    nodes._in_background("i-x", boom)
    assert done.wait(5)
    for _ in range(50):
        if "i-x" in nodes._failures:
            break
        threading.Event().wait(0.02)
    count, after = nodes._failures["i-x"]
    assert count == 1 and after > 0
    nodes._in_background("i-x", lambda: pytest.fail("retried too soon"))
    nodes._failures.pop("i-x", None)
