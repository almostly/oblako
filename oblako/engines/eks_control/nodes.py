"""EC2 instances that join an EKS cluster as nodes.

On EKS a node is an EC2 instance whose bootstrap joins it to the cluster: a
managed node group's Auto Scaling group launches them, Karpenter launches them
with ``CreateFleet``. oblako keeps EC2 in moto, so here an instance becomes a
node by a reconciler in the EKS engine: every few seconds it looks in moto for
instances tagged ``kubernetes.io/cluster/<name>`` (or ``eks:cluster-name``) for
each cluster oblako runs, and

* starts a ``kindest/node`` container for a running instance and joins it to
  the cluster with ``kubeadm join``, named by the instance's private DNS name,
  with ``providerID: aws:///<zone>/<instance-id>``, the instance type, zone and
  region labels, and the ``--node-labels`` and ``--register-with-taints`` its
  user data gives the kubelet (Karpenter's and EKS's bootstrap both do);
* stops the container of a stopped instance (the node goes NotReady) and starts
  it again with the instance;
* deletes the node and its container once the instance is terminated or gone,
  as the AWS cloud controller does.

A node is a container on this machine: it reports the machine's CPU, memory and
architecture, not the instance type's.
"""

from __future__ import annotations

import base64
import binascii
import os
import re
import subprocess
import sys
import threading
import time

import yaml

from . import clusters


def _say(message: str) -> None:
    """Write a line to the EKS engine's log."""
    print(f"oblako eks nodes: {message}", file=sys.stderr, flush=True)


CLUSTER_TAG = "kubernetes.io/cluster/{name}"
EKS_CLUSTER_TAG = "eks:cluster-name"
INSTANCE_LABEL = "oblako.eks/instance-id"
INTERVAL = float(os.environ.get("OBLAKO_EKS_NODE_INTERVAL", "3"))
_LIVE = ("pending", "running")
_stop = threading.Event()
_busy: set[str] = set()  # instance ids with a launch or removal under way
_failures: dict[str, tuple[int, float]] = {}  # instance id -> (count, retry after)
_lock = threading.Lock()


# -----------------------------------------------------------------------------------------------
# Instances in moto
# -----------------------------------------------------------------------------------------------


def _ec2(region: str):
    """Return an EC2 client for moto."""
    import boto3

    from .app import _moto_url

    return boto3.client(
        "ec2",
        endpoint_url=_moto_url(),
        region_name=region,
        aws_access_key_id="oblako",
        aws_secret_access_key="oblako",
    )


def instances(cluster: clusters.Cluster) -> list[dict]:
    """Return the cluster's instances in moto, any state."""
    ec2 = _ec2(cluster.region)
    found: dict[str, dict] = {}
    for key in (CLUSTER_TAG.format(name=cluster.name), EKS_CLUSTER_TAG):
        filters = [{"Name": "tag-key", "Values": [key]}]
        if key == EKS_CLUSTER_TAG:
            filters = [{"Name": f"tag:{key}", "Values": [cluster.name]}]
        for page in ec2.get_paginator("describe_instances").paginate(Filters=filters):
            for reservation in page["Reservations"]:
                for instance in reservation["Instances"]:
                    found[instance["InstanceId"]] = instance
    return list(found.values())


def user_data(cluster: clusters.Cluster, instance_id: str) -> str:
    """Return an instance's user data, decoded ("" if none)."""
    try:
        value = (
            _ec2(cluster.region)
            .describe_instance_attribute(InstanceId=instance_id, Attribute="userData")
            .get("UserData", {})
            .get("Value")
        )
    except Exception:
        return ""
    if not value:
        return ""
    try:
        return base64.b64decode(value).decode("utf-8", "replace")
    except (binascii.Error, ValueError):
        return ""


def _node_configs(text: str) -> list[dict]:
    """Return the AL2023 nodeadm ``NodeConfig`` documents in user data (MIME parts)."""
    found = []
    for chunk in re.split(r"(?m)^--\S*\s*$", text):
        start = chunk.find("apiVersion: node.eks.aws/")
        if start < 0:
            continue
        try:
            doc = yaml.safe_load(chunk[start:])
        except yaml.YAMLError:
            continue
        if isinstance(doc, dict) and doc.get("kind") == "NodeConfig":
            found.append(doc)
    return found


def kubelet_flags(text: str) -> tuple[dict, list[str]]:
    """Return the labels and taints a bootstrap script gives the kubelet.

    Reads ``--node-labels=`` and ``--register-with-taints=`` wherever they are
    (an AL2023 ``NodeConfig``'s ``kubelet.flags``, ``bootstrap.sh
    --kubelet-extra-args``, a plain script), and a ``NodeConfig``'s
    ``kubelet.config.registerWithTaints``, where Karpenter puts its
    ``karpenter.sh/unregistered`` taint.
    """
    labels: dict = {}
    taints: list[str] = []
    for doc in _node_configs(text):
        config = ((doc.get("spec") or {}).get("kubelet") or {}).get("config") or {}
        for taint in config.get("registerWithTaints") or []:
            if isinstance(taint, dict) and taint.get("key"):
                value = f"={taint['value']}" if taint.get("value") else ""
                taints.append(
                    f"{taint['key']}{value}:{taint.get('effect', 'NoSchedule')}"
                )
    for value in re.findall(r"--node-labels[= ]['\"]?([^'\"\s]+)", text):
        for pair in value.split(","):
            key, _, val = pair.partition("=")
            if key:
                labels[key] = val
    for value in re.findall(r"--register-with-taints[= ]['\"]?([^'\"\s]+)", text):
        taints.extend(t for t in value.split(",") if t)
    return labels, taints


def _tags(instance: dict) -> dict:
    """Return an instance's tags as a dict."""
    return {t["Key"]: t["Value"] for t in instance.get("Tags") or []}


def node_name(instance: dict) -> str:
    """Return the node name EKS gives an instance: its private DNS name."""
    return instance.get("PrivateDnsName") or f"{instance['InstanceId']}.ec2.internal"


def node_labels(cluster: clusters.Cluster, instance: dict, data: str) -> dict:
    """Return the labels the node registers with."""
    zone = (instance.get("Placement") or {}).get("AvailabilityZone", "")
    labels = {
        "node.kubernetes.io/instance-type": instance.get("InstanceType", ""),
        "topology.kubernetes.io/zone": zone,
        "topology.kubernetes.io/region": cluster.region,
        "eks.amazonaws.com/cluster": cluster.name,
    }
    found, _ = kubelet_flags(data)
    labels.update(found)
    return {k: v for k, v in labels.items() if v is not None}


# -----------------------------------------------------------------------------------------------
# Node containers
# -----------------------------------------------------------------------------------------------


def container_name(cluster: clusters.Cluster, instance_id: str) -> str:
    """Return the name of the container behind an instance's node."""
    return f"{cluster.kind_name}-{instance_id}"


def _docker(*args: str, stdin: str | None = None, timeout: float = 120):
    """Run a docker command; return the completed process."""
    return subprocess.run(
        ["docker", *args],
        input=stdin,
        capture_output=True,
        text=True,
        timeout=timeout,
        check=False,
    )


def _must(done, what: str) -> str:
    """Raise with a command's error output unless it succeeded."""
    if done.returncode != 0:
        tail = (done.stderr or done.stdout).strip().splitlines()[-3:]
        raise RuntimeError(f"{what} failed: {' '.join(tail)}")
    return done.stdout


def containers(cluster: clusters.Cluster) -> dict[str, dict]:
    """Return the cluster's node containers by instance id: name and running state."""
    done = _docker(
        "ps",
        "-a",
        "--filter",
        f"label=io.x-k8s.kind.cluster={cluster.kind_name}",
        "--filter",
        f"label={INSTANCE_LABEL}",
        "--format",
        '{{.Names}}\t{{.Label "' + INSTANCE_LABEL + '"}}\t{{.State}}',
    )
    found = {}
    for line in done.stdout.splitlines():
        name, instance_id, state = (line.split("\t") + ["", ""])[:3]
        if instance_id:
            found[instance_id] = {"name": name, "running": state == "running"}
    return found


def _control_plane(cluster: clusters.Cluster) -> str:
    """Return the control-plane container's name."""
    return f"{cluster.kind_name}-control-plane"


def join_configuration(
    cluster: clusters.Cluster, instance: dict, data: str, token: str, ca_hash: str
) -> dict:
    """Return the kubeadm JoinConfiguration for an instance's node."""
    zone = (instance.get("Placement") or {}).get("AvailabilityZone", "")
    _, taints = kubelet_flags(data)
    labels = node_labels(cluster, instance, data)
    args = [
        {"name": "provider-id", "value": f"aws:///{zone}/{instance['InstanceId']}"},
        {
            "name": "node-labels",
            "value": ",".join(f"{k}={v}" for k, v in sorted(labels.items())),
        },
    ]
    if taints:
        args.append({"name": "register-with-taints", "value": ",".join(taints)})
    return {
        "apiVersion": "kubeadm.k8s.io/v1beta4",
        "kind": "JoinConfiguration",
        "discovery": {
            "bootstrapToken": {
                "apiServerEndpoint": f"{_control_plane(cluster)}:6443",
                "token": token,
                "caCertHashes": [ca_hash],
            }
        },
        "nodeRegistration": {
            "name": node_name(instance),
            "criSocket": "unix:///run/containerd/containerd.sock",
            "kubeletExtraArgs": args,
            "taints": [],  # only the ones the user data asks for
        },
    }


def _join_token(cluster: clusters.Cluster) -> tuple[str, str]:
    """Create a bootstrap token on the control plane; return (token, CA hash)."""
    out = _must(
        _docker(
            "exec",
            _control_plane(cluster),
            "kubeadm",
            "token",
            "create",
            "--ttl",
            "15m",
            "--print-join-command",
        ),
        "kubeadm token create",
    )
    token = re.search(r"--token (\S+)", out)
    ca_hash = re.search(r"--discovery-token-ca-cert-hash (\S+)", out)
    if not (token and ca_hash):
        raise RuntimeError("kubeadm printed no join command")
    return token.group(1), ca_hash.group(1)


def complete_instance(cluster: clusters.Cluster, instance: dict) -> None:
    """Fill in what moto leaves out of an instance launched from a launch template.

    moto's ``CreateFleet`` puts the template's security groups on the network
    interface only, so ``DescribeInstances`` shows none, and Karpenter would see
    every node as drifted from its EC2NodeClass and replace it.
    """
    if instance.get("SecurityGroups"):
        return
    groups = sorted(
        {
            group["GroupId"]
            for interface in instance.get("NetworkInterfaces") or []
            for group in interface.get("Groups") or []
        }
    )
    if groups:
        _ec2(cluster.region).modify_instance_attribute(
            InstanceId=instance["InstanceId"], Groups=groups
        )


def launch(cluster: clusters.Cluster, instance: dict) -> None:
    """Start the instance's node container and join it to the cluster."""
    instance_id = instance["InstanceId"]
    complete_instance(cluster, instance)
    name = container_name(cluster, instance_id)
    image = _must(
        _docker("inspect", _control_plane(cluster), "--format", "{{.Config.Image}}"),
        "docker inspect",
    ).strip()
    data = user_data(cluster, instance_id)
    _docker("rm", "-f", name)
    _must(
        _docker(
            "run",
            "-d",
            "--name",
            name,
            "--hostname",
            node_name(instance).split(".")[0],
            "--privileged",
            "--security-opt",
            "seccomp=unconfined",
            "--security-opt",
            "apparmor=unconfined",
            "--security-opt",
            "label=disable",
            "--tmpfs",
            "/run",
            "--tmpfs",
            "/tmp",
            "-v",
            "/var",
            "-v",
            "/lib/modules:/lib/modules:ro",
            "--network",
            "kind",
            "--label",
            f"io.x-k8s.kind.cluster={cluster.kind_name}",
            "--label",
            "io.x-k8s.kind.role=worker",
            "--label",
            f"{INSTANCE_LABEL}={instance_id}",
            image,
        ),
        "docker run",
    )
    # containerd starts with the node's systemd
    for _ in range(60):
        if _docker("exec", name, "crictl", "info", timeout=10).returncode == 0:
            break
        time.sleep(1)
    token, ca_hash = _join_token(cluster)
    config = join_configuration(cluster, instance, data, token, ca_hash)
    _must(
        _docker(
            "exec",
            "-i",
            name,
            "sh",
            "-c",
            "mkdir -p /kind && cat > /kind/join.yaml",
            stdin=yaml.safe_dump(config),
        ),
        "writing the join configuration",
    )
    _must(
        _docker(
            "exec",
            name,
            "kubeadm",
            "join",
            "--config",
            "/kind/join.yaml",
            "--skip-phases=preflight",
            timeout=300,
        ),
        "kubeadm join",
    )
    _say(f"{instance_id} joined {cluster.name} as {node_name(instance)}")


def _kubectl(cluster: clusters.Cluster, *args: str):
    """Run kubectl with the cluster's admin kubeconfig."""
    return subprocess.run(
        ["kubectl", "--kubeconfig", str(cluster.kubeconfig), *args],
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )


def remove(cluster: clusters.Cluster, instance_id: str, node: str | None) -> None:
    """Delete an instance's node and its container."""
    if node is None:
        found = _kubectl(
            cluster,
            "get",
            "nodes",
            "-o",
            "jsonpath={range .items[?(@.spec.providerID)]}"
            "{.metadata.name}{'\\t'}{.spec.providerID}{'\\n'}{end}",
        ).stdout
        for line in found.splitlines():
            name, _, provider = line.partition("\t")
            if provider.endswith("/" + instance_id):
                node = name
    if node:
        _kubectl(cluster, "delete", "node", node, "--wait=false")
    _docker("rm", "-f", container_name(cluster, instance_id))
    _say(f"{instance_id} left {cluster.name}")


# -----------------------------------------------------------------------------------------------
# The reconciler
# -----------------------------------------------------------------------------------------------


def _in_background(instance_id: str, work, *args) -> None:
    """Run a launch or removal in a thread, once per instance at a time."""
    with _lock:
        count, after = _failures.get(instance_id, (0, 0.0))
        if instance_id in _busy or time.time() < after:
            return
        _busy.add(instance_id)

    def run():
        """Do the work; on failure, record it and when to try again."""
        try:
            work(*args)
            with _lock:
                _failures.pop(instance_id, None)
        except Exception as err:  # retried later, backing off
            _say(f"node for {instance_id} failed, will retry: {err}")
            with _lock:
                _failures[instance_id] = (
                    count + 1,
                    time.time() + min(60, 5 * 2**count),
                )
        finally:
            with _lock:
                _busy.discard(instance_id)

    threading.Thread(target=run, daemon=True).start()


def reconcile(cluster: clusters.Cluster) -> None:
    """Bring the cluster's node containers in line with its instances, once."""
    if cluster.status != "ACTIVE" or not cluster.kubeconfig.exists():
        return
    wanted = {i["InstanceId"]: i for i in instances(cluster)}
    have = containers(cluster)
    for instance_id, instance in wanted.items():
        state = instance["State"]["Name"]
        container = have.get(instance_id)
        if state in _LIVE and container is None:
            _in_background(instance_id, launch, cluster, instance)
        elif state in _LIVE and not container["running"]:
            _docker("start", container["name"])
        elif state in ("stopping", "stopped") and container and container["running"]:
            _docker("stop", container["name"])
        elif state in ("shutting-down", "terminated") and container is not None:
            _in_background(
                instance_id, remove, cluster, instance_id, node_name(instance)
            )
    for instance_id in set(have) - set(wanted):  # gone from moto (moto restarted)
        _in_background(instance_id, remove, cluster, instance_id, None)


def run_forever() -> None:
    """Reconcile every active cluster until :func:`stop` is called."""
    while not _stop.wait(INTERVAL):
        for cluster in clusters.all_clusters():
            try:
                reconcile(cluster)
            except Exception:  # moto or docker down: try again next round
                pass


def start() -> threading.Thread:
    """Start the reconciler in a daemon thread."""
    _stop.clear()
    thread = threading.Thread(target=run_forever, name="eks-nodes", daemon=True)
    thread.start()
    return thread


def stop() -> None:
    """Stop the reconciler."""
    _stop.set()


# -----------------------------------------------------------------------------------------------
# Managed node groups
# -----------------------------------------------------------------------------------------------

NODEGROUP_TAG = "eks:nodegroup-name"
_EFFECTS = {
    "NO_SCHEDULE": "NoSchedule",
    "NO_EXECUTE": "NoExecute",
    "PREFER_NO_SCHEDULE": "PreferNoSchedule",
}


def _eks(region: str):
    """Return an EKS client for moto, which keeps node groups' configuration."""
    import boto3

    from .app import _moto_url

    return boto3.client(
        "eks",
        endpoint_url=_moto_url(),
        region_name=region,
        aws_access_key_id="oblako",
        aws_secret_access_key="oblako",
    )


def nodegroup_user_data(cluster: clusters.Cluster, nodegroup: dict) -> str:
    """Return the bootstrap user data EKS gives a node group's instances."""
    labels = {
        "eks.amazonaws.com/nodegroup": nodegroup["nodegroupName"],
        "eks.amazonaws.com/capacityType": nodegroup.get("capacityType") or "ON_DEMAND",
        **(nodegroup.get("labels") or {}),
    }
    taints = [
        f"{t['key']}={t.get('value', '')}:{_EFFECTS.get(t.get('effect'), 'NoSchedule')}"
        for t in nodegroup.get("taints") or []
    ]
    extra = "--node-labels=" + ",".join(f"{k}={v}" for k, v in labels.items())
    if taints:
        extra += " --register-with-taints=" + ",".join(taints)
    return f"#!/bin/bash\n/etc/eks/bootstrap.sh {cluster.name} --kubelet-extra-args '{extra}'\n"


def _subnets(ec2, wanted: list[str]) -> list[str | None]:
    """Return the node group's subnets that exist in moto (else the default VPC's)."""
    known = {s["SubnetId"] for s in ec2.describe_subnets()["Subnets"]}
    found = [s for s in wanted if s in known]
    return found or [None]


def scale_nodegroup(
    cluster: clusters.Cluster, name: str, deleting: bool = False
) -> None:
    """Launch or terminate the node group's instances to match its desired size."""
    ec2 = _ec2(cluster.region)
    filters = [
        {"Name": f"tag:{NODEGROUP_TAG}", "Values": [name]},
        {"Name": f"tag:{EKS_CLUSTER_TAG}", "Values": [cluster.name]},
        {"Name": "instance-state-name", "Values": ["pending", "running", "stopped"]},
    ]
    live = [
        i
        for r in ec2.describe_instances(Filters=filters)["Reservations"]
        for i in r["Instances"]
    ]
    if deleting:
        desired, nodegroup = 0, None
    else:
        nodegroup = _eks(cluster.region).describe_nodegroup(
            clusterName=cluster.name, nodegroupName=name
        )["nodegroup"]
        desired = int((nodegroup.get("scalingConfig") or {}).get("desiredSize", 0))
    if len(live) > desired:  # scale in: newest first, as an ASG's default policy
        live.sort(key=lambda i: str(i.get("LaunchTime")), reverse=True)
        doomed = [i["InstanceId"] for i in live[: len(live) - desired]]
        ec2.terminate_instances(InstanceIds=doomed)
        return
    if len(live) == desired or nodegroup is None:
        return
    image = ec2.describe_images(Owners=["amazon"])["Images"][0]["ImageId"]
    types = nodegroup.get("instanceTypes") or ["t3.medium"]
    subnets = _subnets(ec2, nodegroup.get("subnets") or [])
    data = nodegroup_user_data(cluster, nodegroup)
    tags = [
        {"Key": NODEGROUP_TAG, "Value": name},
        {"Key": EKS_CLUSTER_TAG, "Value": cluster.name},
        {"Key": CLUSTER_TAG.format(name=cluster.name), "Value": "owned"},
        {"Key": "Name", "Value": f"{cluster.name}-{name}-Node"},
    ]
    for index in range(desired - len(live)):
        subnet = subnets[(len(live) + index) % len(subnets)]
        extra = {"SubnetId": subnet} if subnet else {}
        ec2.run_instances(
            ImageId=image,
            InstanceType=types[0],
            MinCount=1,
            MaxCount=1,
            UserData=data,
            TagSpecifications=[{"ResourceType": "instance", "Tags": tags}],
            **extra,
        )
