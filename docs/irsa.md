# IAM enforcement and IRSA

oblako's endpoints accept any keys and allow every call (see
[Security model](security.md)). The **IAM gateway** is the exception, and it's
opt-in: code that calls AWS through it must sign with credentials oblako
issued, and gets only what its role's policies allow. **EKS** clusters run on
kind, and their pods get those credentials through IAM roles for service
accounts (IRSA), as on EKS.

## Start it

```bash
oblako up moto          # IAM, STS and Secrets Manager state
oblako up iam-gateway   # :8019
oblako up eks           # :8023 (EKS API) and :8024 (pod identity webhook); needs kind and kubectl
oblako configure        # the profile's eks endpoint now points at :8023
```

## The gateway

Point a client at `http://localhost:8019` with `AWS_ENDPOINT_URL`. The gateway
serves every service on that one endpoint, routing each request by the service
named in its signature, and for each request:

1. **Authenticates.** It checks the SigV4 signature (the `Authorization` header
   or a presigned URL, within 15 minutes of the clock) against the secret it
   holds for the access key, and the session token of temporary credentials.
   The keys it knows are the role sessions its STS issued and the `oblako`
   profile's keys, which act as the account's root user. It refuses any other
   key with `InvalidClientTokenId` (`InvalidAccessKeyId` on S3).
2. **Answers STS.** `AssumeRoleWithWebIdentity` (unsigned, as on AWS),
   `AssumeRole` and `GetCallerIdentity`.
3. **Authorizes role sessions.** It names the IAM actions and resource ARNs the
   call needs, from botocore's service models. For example, `CopyObject` needs
   `s3:GetObject` on the source and `s3:PutObject` on the target. It then
   evaluates the role's managed and inline policies, with `Condition`,
   `NotAction`, `NotResource` and policy variables. A denied call gets AWS's
   `AccessDenied` for that service's protocol, with AWS's wording:

   ```
   User: arn:aws:sts::123456789012:assumed-role/reader/pod-1 is not authorized to perform:
   secretsmanager:GetSecretValue on resource: arn:aws:secretsmanager:us-east-1:123456789012:secret:ops/root-aGlfjU
   because no identity-based policy allows the secretsmanager:GetSecretValue action
   ```

4. **Forwards** an allowed call unchanged to oblako's endpoint for the service.

Policy changes take effect within two seconds. Sessions are kept in
`~/.oblako/iam/sessions.json`, so they survive a restart of the gateway.

## IRSA on an EKS cluster

```python
import json, boto3

eks = boto3.client("eks")      # AWS_PROFILE=oblako
iam = boto3.client("iam")

eks.create_cluster(name="demo", roleArn="arn:aws:iam::123456789012:role/eks",
                   resourcesVpcConfig={})
eks.get_waiter("cluster_active").wait(name="demo")      # about 30 s
issuer = eks.describe_cluster(name="demo")["cluster"]["identity"]["oidc"]["issuer"]
provider = iam.create_open_id_connect_provider(
    Url=issuer, ClientIDList=["sts.amazonaws.com"], ThumbprintList=["0" * 40],
)["OpenIDConnectProviderArn"]
oidc = issuer.removeprefix("https://")
iam.create_role(RoleName="reader", AssumeRolePolicyDocument=json.dumps({
    "Version": "2012-10-17",
    "Statement": [{
        "Effect": "Allow",
        "Principal": {"Federated": provider},
        "Action": "sts:AssumeRoleWithWebIdentity",
        "Condition": {"StringEquals": {
            f"{oidc}:sub": "system:serviceaccount:app:reader",
            f"{oidc}:aud": "sts.amazonaws.com",
        }},
    }],
}))
```

```bash
export KUBECONFIG=~/.oblako/eks/demo/kubeconfig
kubectl create namespace app
kubectl create serviceaccount reader -n app
kubectl annotate serviceaccount reader -n app \
  eks.amazonaws.com/role-arn=arn:aws:iam::123456789012:role/reader
```

A pod that runs as `reader` gets `AWS_ROLE_ARN`, `AWS_WEB_IDENTITY_TOKEN_FILE`
and a projected token, as on EKS. The AWS SDKs and CLI exchange the token for
the role's credentials with no code of yours involved.

How it works:

- **The cluster.** `CreateCluster` starts a kind cluster, `oblako-eks-<name>`.
  Its API server signs service-account tokens with the key of a new OIDC issuer,
  `https://oidc.eks.<region>.amazonaws.com/id/<ID>`, which oblako keeps in
  `~/.oblako/iam/oidc/<ID>/`. oblako's STS verifies tokens with that key
  locally and never fetches the issuer URL. `DescribeCluster` reports the
  cluster's real status, the API server's endpoint and CA, and the issuer.
  `DeleteCluster` deletes the kind cluster and the key.
- **The webhook.** oblako serves a mutating admission webhook from this
  machine over HTTPS on 8024, where it also serves local issuers. It makes the same changes as EKS's
  `amazon-eks-pod-identity-webhook`, honoring the `audience`,
  `token-expiration` and `sts-regional-endpoints` annotations. It also sets
  `AWS_ENDPOINT_URL` to the gateway, unless the pod sets it itself, and
  `AWS_ENDPOINT_URL_STS` with it: the AWS SDK for Go v2 asks STS for web
  identity credentials before it reads `AWS_ENDPOINT_URL`, so without it Go
  programs (Karpenter, the AWS Load Balancer Controller) would call AWS's STS. Like EKS's,
  the webhook fails open: pods still start when oblako isn't running, without
  credentials.
- **STS.** `AssumeRoleWithWebIdentity` checks the token's signature and
  expiry. It then requires an IAM OIDC provider registered for the issuer,
  with the token's audience among its client IDs. Last, it checks the role's
  trust policy, with `<issuer>:sub` and `<issuer>:aud` as condition keys.

## An issuer tools can fetch

By default a cluster's issuer has EKS's form, which oblako never fetches. Tools
that do fetch the issuer, such as Terraform's `data "tls_certificate"` (for the
provider's thumbprint) or `eksctl utils associate-iam-oidc-provider`, would then
go to AWS. For those, put the issuer on oblako. Either tag the cluster with
`oblako:oidc-issuer` = `local`, or set `OBLAKO_OIDC_ISSUER=local` for the EKS
engine:

```bash
aws eks create-cluster --name demo --role-arn arn:aws:iam::123456789012:role/eks \
  --resources-vpc-config '{}' --tags oblako:oidc-issuer=local
# identity.oidc.issuer: https://localhost:8024/id/<ID>
```

The EKS engine serves the issuer's discovery document and keys over HTTPS on
8024, with a certificate from its own CA, `~/.oblako/eks/webhook/ca.crt`. The
chain it serves starts with that CA, as EKS's issuer chain starts with its root.
A client has to trust the CA. For a Go tool on Linux, such as Terraform or
eksctl, set `SSL_CERT_FILE` to it. On macOS, add it to the keychain yourself:

```bash
sudo security add-trusted-cert -d -r trustRoot \
  -k /Library/Keychains/System.keychain ~/.oblako/eks/webhook/ca.crt
```

Alternatively, Terraform's `tls_certificate` takes `verify_chain = false`.

The IAM OIDC provider and the trust policy's condition keys then use
`localhost:8024/id/<ID>` (`localhost:8024/id/<ID>:sub`) instead of
`oidc.eks.<region>.amazonaws.com/id/<ID>`.

Clusters reach the gateway and the webhook on `host.docker.internal` under
Docker Desktop, and on the docker bridge's gateway under other Docker engines.

## kubectl with IAM

Each cluster's API server sends bearer tokens it can't check itself to oblako
(the token webhook on 8024), so `aws eks get-token` works as on EKS:

```bash
export AWS_PROFILE=oblako AWS_ENDPOINT_URL_EKS=http://localhost:8023
aws eks create-cluster --name demo --role-arn arn:aws:iam::123456789012:role/eks \
  --resources-vpc-config '{}' --access-config authenticationMode=API_AND_CONFIG_MAP
aws eks update-kubeconfig --name demo
kubectl auth whoami          # arn:aws:iam::123456789012:root, the cluster's creator
```

A token is a presigned STS `GetCallerIdentity` URL with the cluster's name in
its signed `x-k8s-aws-id` header. oblako checks it with the secret it holds:
the `oblako` profile's keys (the account's root user) or a role session the IAM
gateway's STS issued (`aws sts assume-role --endpoint-url http://localhost:8019`).
A token for another cluster, with other keys, or older than 15 minutes is
refused.

Who the caller is inside the cluster follows the cluster's
`accessConfig.authenticationMode`, as on EKS:

- **Access entries** (`API`, `API_AND_CONFIG_MAP`): `create-access-entry`
  gives a role or user a username (by default the session's ARN) and
  Kubernetes groups; `associate-access-policy` grants `AmazonEKSClusterAdminPolicy`,
  `AmazonEKSAdminPolicy`, `AmazonEKSEditPolicy` or `AmazonEKSViewPolicy`,
  cluster-wide or in named namespaces.
- **The `aws-auth` ConfigMap** (`CONFIG_MAP`, `API_AND_CONFIG_MAP`): `mapRoles`
  and `mapUsers` in `kube-system/aws-auth`, with `{{SessionName}}` and
  `{{AccountID}}` in usernames. An access entry wins over it.

`CONFIG_MAP` is the default, as for clusters created through the EKS API, and
`update-cluster-config --access-config` moves a cluster on toward `API`, never
back. The creator is an admin unless `bootstrapClusterCreatorAdminPermissions`
is false. A caller with neither an entry nor a mapping gets `Unauthorized`.

The admin kubeconfig in `~/.oblako/eks/<name>/kubeconfig` keeps working
without IAM.

## What it doesn't check

- Resource-based policies (S3 bucket policies, KMS key policies, secret
  policies), permissions boundaries, SCPs and session policies.
- IAM users' own access keys. Sign as a role session, or as the admin profile.
- Calls the gateway can't map to an operation. A role session is refused;
  the admin profile is forwarded to moto.
- Signatures on the chunks of a streaming upload. The seed signature is
  checked; the chunks pass through.
- EKS's own access-policy authorizer. oblako binds each access policy to the
  nearest Kubernetes role (`cluster-admin`, `admin`, `edit`, `view`), so the
  permissions are Kubernetes' versions of those, not EKS's exact lists.
- Access entries of type `EC2_LINUX`, `FARGATE_LINUX` and the other node types.
- Nodes: a cluster starts with its control-plane node; node groups and
  Karpenter add EC2 instances as nodes ([EKS nodes and Karpenter](eks-nodes.md)).
