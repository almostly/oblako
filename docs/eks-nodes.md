# EKS nodes and Karpenter

An oblako EKS cluster starts as one kind node, its control plane. Worker nodes
come the way they do on EKS: from EC2 instances. The EKS engine watches moto for
instances tagged `kubernetes.io/cluster/<name>` (or `eks:cluster-name`), and
turns each running one into a real node:

- a `kindest/node` container joins the cluster with `kubeadm join`, named by
  the instance's private DNS name, with `providerID: aws:///<zone>/<instance-id>`;
- it is labeled with the instance type, zone and region
  (`node.kubernetes.io/instance-type`, `topology.kubernetes.io/zone`,
  `topology.kubernetes.io/region`), plus the `--node-labels` and taints its user
  data gives the kubelet: `bootstrap.sh --kubelet-extra-args`, or an AL2023
  `NodeConfig` (`kubelet.flags`, `kubelet.config.registerWithTaints`);
- stopping the instance stops the node (it goes NotReady), starting it starts it
  again, and terminating it deletes the node and its container.

So anything that launches instances for a cluster gets nodes.

## Managed node groups

`CreateNodegroup` launches `scalingConfig.desiredSize` instances, labeled
`eks.amazonaws.com/nodegroup` and `eks.amazonaws.com/capacityType`, with the
group's `labels` and `taints`. `UpdateNodegroupConfig` scales it (newest
instances go first), and `DeleteNodegroup` terminates them.

```bash
export AWS_PROFILE=oblako AWS_ENDPOINT_URL_EKS=http://localhost:8023
aws eks create-nodegroup --cluster-name demo --nodegroup-name workers \
  --node-role arn:aws:iam::123456789012:role/node --subnets subnet-0 \
  --labels team=data --scaling-config minSize=1,maxSize=3,desiredSize=2
kubectl get nodes -L eks.amazonaws.com/nodegroup,node.kubernetes.io/instance-type
```

## Karpenter

Karpenter runs as on EKS: its controller uses IRSA (the IAM gateway holds it to
its role), reads the cluster from `DescribeCluster`, and launches instances with
`CreateFleet`, which join as nodes. It registers them, consolidates them, and
terminates them when they're empty. Set it up as in Karpenter's
getting-started guide, against oblako:

1. An IAM OIDC provider for the cluster's issuer, a controller role trusted by
   `system:serviceaccount:kube-system:karpenter` (with `ec2:*`, the
   `iam:*InstanceProfile*` actions, `iam:PassRole`, `ssm:GetParameter` and
   `eks:DescribeCluster`), and a node role.
2. The tag `karpenter.sh/discovery=<cluster>` on moto's subnets and a security
   group.
3. A managed node group for the controller: its chart spreads it over zones,
   and the control-plane node has none.
4. The chart, with `settings.clusterName`, `settings.clusterEndpoint`,
   `settings.isolatedVPC=true` (there is no Pricing API) and the role on the
   service account: `helm install`, or `helm template ... | kubectl apply
   --server-side -f -`.
5. An `EC2NodeClass` whose `amiSelectorTerms` names a moto AMI by `id`, with
   `amiFamily: AL2023`, and a `NodePool`.

`tests/eks/test_eks_karpenter.py` does all of it (run it with
`OBLAKO_TEST_KARPENTER=1`).

## What's different from EKS

- A node is a container on this machine. It reports the machine's CPU, memory
  and architecture, not its instance type's, so a NodePool should ask for the
  machine's architecture (`arm64` on Apple silicon, with families such as
  `m7g`).
- Nodes have the container's address, not the instance's `PrivateIpAddress`.
- Node groups launch instances directly, without an Auto Scaling group, and
  don't replace unhealthy ones.
- Karpenter's interruption queue gets no Spot interruption or rebalance events.
- moto's `CreateFleet` leaves an instance's security groups on its network
  interface only. oblako copies them onto the instance before it joins, or
  Karpenter would see every node as drifted.
