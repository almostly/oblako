"""The pod identity webhook: what makes a pod use IRSA.

On EKS, a mutating admission webhook rewrites every new pod whose service
account carries ``eks.amazonaws.com/role-arn``: it projects a service-account
token for the ``sts.amazonaws.com`` audience into the pod and sets
``AWS_ROLE_ARN`` and ``AWS_WEB_IDENTITY_TOKEN_FILE``, which the AWS SDKs'
default credential chain turns into ``AssumeRoleWithWebIdentity``.

oblako serves the same webhook from the host, over HTTPS on 8024, for the kind
clusters behind its EKS clusters. It makes the same changes as AWS's
``amazon-eks-pod-identity-webhook`` (honoring its ``audience``,
``token-expiration`` and ``sts-regional-endpoints`` annotations), and adds
``AWS_ENDPOINT_URL`` pointing at the IAM gateway, so the pod's AWS calls reach
oblako, and are held to its role, instead of AWS. A pod that sets
``AWS_ENDPOINT_URL`` itself keeps its own.
"""

from __future__ import annotations

import base64
import datetime as dt
import ipaddress
import json
import subprocess
from pathlib import Path

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID

from oblako import ports

from . import clusters

ROLE_ANNOTATION = "eks.amazonaws.com/role-arn"
AUDIENCE_ANNOTATION = "eks.amazonaws.com/audience"
EXPIRATION_ANNOTATION = "eks.amazonaws.com/token-expiration"
REGIONAL_ANNOTATION = "eks.amazonaws.com/sts-regional-endpoints"
TOKEN_DIR = "/var/run/secrets/eks.amazonaws.com/serviceaccount"
VOLUME = "aws-iam-token"
DESKTOP_HOST = "host.docker.internal"  # Docker Desktop's name for this machine
WEBHOOK_NAME = "oblako-pod-identity-webhook"


# -----------------------------------------------------------------------------------------------
# TLS: the API server only calls webhooks over HTTPS
# -----------------------------------------------------------------------------------------------


def host_address() -> str:
    """Return the address kind nodes and their pods reach this machine on.

    Docker Desktop routes ``host.docker.internal`` to this machine's loopback,
    where oblako's engines listen. Native Linux Docker (and Colima, Podman) has
    no such name in a kind node; there oblako's engines also listen on the docker
    bridge's gateway (see ``oblako.services.backends.bind_addresses``), which a
    container on kind's network reaches as an address of the host.
    """
    from oblako.services import backends

    try:
        found = backends.bind_addresses(backends.docker_client(timeout=3))
    except Exception:
        return DESKTOP_HOST
    others = [a for a in found if a not in ("127.0.0.1", "::1", "0.0.0.0", "::")]
    return others[0] if others else DESKTOP_HOST


def tls_dir() -> Path:
    """Return the directory holding the webhook's CA and certificate."""
    return clusters.state_dir() / "webhook"


def _names(host: str) -> list[x509.GeneralName]:
    """Return the names the server certificate is valid for."""
    names: list[x509.GeneralName] = [
        x509.DNSName(DESKTOP_HOST),
        x509.DNSName("localhost"),
        x509.IPAddress(ipaddress.ip_address("127.0.0.1")),
    ]
    try:
        names.append(x509.IPAddress(ipaddress.ip_address(host)))
    except ValueError:
        pass  # a DNS name, already listed
    return names


def _covers(cert_file: Path, host: str) -> bool:
    """Whether an existing certificate is valid for ``host``."""
    cert = x509.load_pem_x509_certificate(cert_file.read_bytes())
    san = cert.extensions.get_extension_for_class(x509.SubjectAlternativeName).value
    try:
        return ipaddress.ip_address(host) in san.get_values_for_type(x509.IPAddress)
    except ValueError:
        return host in san.get_values_for_type(x509.DNSName)


def ensure_tls(host: str | None = None) -> tuple[Path, Path, bytes]:
    """Create a CA and a server certificate valid for the host address (once).

    Returns the certificate file, the key file and the CA's PEM, which the
    webhook registration carries as its ``caBundle``. A certificate that doesn't
    cover ``host`` (the docker bridge's address changed) is issued again.
    """
    host = host or host_address()
    directory = tls_dir()
    cert_file, key_file, ca_file = (
        directory / "tls.crt",
        directory / "tls.key",
        directory / "ca.crt",
    )
    if (
        cert_file.exists()
        and key_file.exists()
        and ca_file.exists()
        and _covers(cert_file, host)
    ):
        return cert_file, key_file, ca_file.read_bytes()
    directory.mkdir(parents=True, exist_ok=True)
    directory.chmod(0o700)
    now = dt.datetime.now(dt.timezone.utc)
    ca_key = ec.generate_private_key(ec.SECP256R1())
    ca_name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "oblako webhook CA")])
    ca = (
        x509.CertificateBuilder()
        .subject_name(ca_name)
        .issuer_name(ca_name)
        .public_key(ca_key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - dt.timedelta(minutes=5))
        .not_valid_after(now + dt.timedelta(days=3650))
        .add_extension(x509.BasicConstraints(ca=True, path_length=0), critical=True)
        .sign(ca_key, hashes.SHA256())
    )
    key = ec.generate_private_key(ec.SECP256R1())
    cert = (
        x509.CertificateBuilder()
        .subject_name(x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, host)]))
        .issuer_name(ca_name)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - dt.timedelta(minutes=5))
        .not_valid_after(now + dt.timedelta(days=3650))
        .add_extension(
            x509.SubjectAlternativeName(_names(host)),
            critical=False,
        )
        .sign(ca_key, hashes.SHA256())
    )
    key_file.write_bytes(
        key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        )
    )
    key_file.chmod(0o600)
    cert_file.write_bytes(cert.public_bytes(serialization.Encoding.PEM))
    ca_pem = ca.public_bytes(serialization.Encoding.PEM)
    ca_file.write_bytes(ca_pem)
    return cert_file, key_file, ca_pem


# -----------------------------------------------------------------------------------------------
# Registration in a cluster
# -----------------------------------------------------------------------------------------------


def configuration(
    cluster_name: str, ca_pem: bytes, port: int | None = None, host: str | None = None
) -> dict:
    """Return the MutatingWebhookConfiguration that sends new pods to this webhook."""
    port = port or ports.EKS_WEBHOOK
    host = host or host_address()
    return {
        "apiVersion": "admissionregistration.k8s.io/v1",
        "kind": "MutatingWebhookConfiguration",
        "metadata": {"name": WEBHOOK_NAME},
        "webhooks": [
            {
                "name": "iam-for-pods.oblako.local",
                "admissionReviewVersions": ["v1"],
                "sideEffects": "None",
                # as on EKS: pods still start if oblako isn't answering
                "failurePolicy": "Ignore",
                "timeoutSeconds": 10,
                "clientConfig": {
                    "url": f"https://{host}:{port}/mutate/{cluster_name}",
                    "caBundle": base64.b64encode(ca_pem).decode(),
                },
                "rules": [
                    {
                        "operations": ["CREATE"],
                        "apiGroups": [""],
                        "apiVersions": ["v1"],
                        "resources": ["pods"],
                    }
                ],
                "namespaceSelector": {
                    "matchExpressions": [
                        {
                            "key": "kubernetes.io/metadata.name",
                            "operator": "NotIn",
                            "values": ["kube-system", "local-path-storage"],
                        }
                    ]
                },
            }
        ],
    }


def register(cluster: clusters.Cluster) -> None:
    """Install the webhook configuration in a cluster."""
    _, _, ca_pem = ensure_tls()
    manifest = json.dumps(configuration(cluster.name, ca_pem))
    subprocess.run(
        ["kubectl", "--kubeconfig", str(cluster.kubeconfig), "apply", "-f", "-"],
        input=manifest,
        capture_output=True,
        text=True,
        check=True,
        timeout=60,
    )


# -----------------------------------------------------------------------------------------------
# Mutation
# -----------------------------------------------------------------------------------------------


def service_account(cluster: clusters.Cluster, namespace: str, name: str) -> dict:
    """Read a service account from the cluster (empty if it can't be read)."""
    done = subprocess.run(
        [
            "kubectl",
            "--kubeconfig",
            str(cluster.kubeconfig),
            "get",
            "serviceaccount",
            name,
            "-n",
            namespace,
            "-o",
            "json",
        ],
        capture_output=True,
        text=True,
        timeout=10,
        check=False,
    )
    if done.returncode != 0:
        return {}
    try:
        return json.loads(done.stdout)
    except ValueError:
        return {}


def patch(pod: dict, annotations: dict, region: str, gateway_url: str) -> list[dict]:
    """Return the JSON patch that gives a pod its role, as EKS's webhook does.

    Empty when the service account has no role, or the pod already has one.
    """
    role_arn = annotations.get(ROLE_ANNOTATION)
    if not role_arn:
        return []
    spec = pod.get("spec") or {}
    audience = annotations.get(AUDIENCE_ANNOTATION, "sts.amazonaws.com")
    try:
        expiration = max(600, int(annotations.get(EXPIRATION_ANNOTATION, 86400)))
    except ValueError:
        expiration = 86400
    env = [
        {"name": "AWS_ROLE_ARN", "value": role_arn},
        {"name": "AWS_WEB_IDENTITY_TOKEN_FILE", "value": f"{TOKEN_DIR}/token"},
        {"name": "AWS_STS_REGIONAL_ENDPOINTS", "value": "regional"},
        {"name": "AWS_DEFAULT_REGION", "value": region},
        {"name": "AWS_REGION", "value": region},
    ]
    if annotations.get(REGIONAL_ANNOTATION) == "false":
        env[2] = {"name": "AWS_STS_REGIONAL_ENDPOINTS", "value": "legacy"}
    mount = {"name": VOLUME, "mountPath": TOKEN_DIR, "readOnly": True}
    ops: list[dict] = []
    for kind in ("initContainers", "containers"):
        for i, container in enumerate(spec.get(kind) or []):
            have = {e.get("name") for e in container.get("env") or []}
            if "AWS_ROLE_ARN" in have:
                continue
            wanted = [e for e in env if e["name"] not in have]
            if "AWS_ENDPOINT_URL" not in have:
                wanted.append({"name": "AWS_ENDPOINT_URL", "value": gateway_url})
            base = f"/spec/{kind}/{i}"
            if container.get("env"):
                ops += [
                    {"op": "add", "path": f"{base}/env/-", "value": e} for e in wanted
                ]
            else:
                ops.append({"op": "add", "path": f"{base}/env", "value": wanted})
            mounts = container.get("volumeMounts") or []
            if any(m.get("name") == VOLUME for m in mounts):
                continue
            if mounts:
                ops.append(
                    {"op": "add", "path": f"{base}/volumeMounts/-", "value": mount}
                )
            else:
                ops.append(
                    {"op": "add", "path": f"{base}/volumeMounts", "value": [mount]}
                )
    if not ops:
        return []
    volume = {
        "name": VOLUME,
        "projected": {
            "sources": [
                {
                    "serviceAccountToken": {
                        "audience": audience,
                        "expirationSeconds": expiration,
                        "path": "token",
                    }
                }
            ]
        },
    }
    volumes = spec.get("volumes") or []
    if not any(v.get("name") == VOLUME for v in volumes):
        if volumes:
            ops.append({"op": "add", "path": "/spec/volumes/-", "value": volume})
        else:
            ops.append({"op": "add", "path": "/spec/volumes", "value": [volume]})
    return ops


def review(cluster: clusters.Cluster, request: dict, gateway_url: str) -> dict:
    """Answer one AdmissionReview request: allow the pod, with the patch if any."""
    uid = request.get("uid", "")
    response: dict = {"uid": uid, "allowed": True}
    pod = request.get("object") or {}
    namespace = request.get("namespace") or pod.get("metadata", {}).get(
        "namespace", "default"
    )
    sa_name = (pod.get("spec") or {}).get("serviceAccountName") or "default"
    sa = service_account(cluster, namespace, sa_name)
    annotations = (sa.get("metadata") or {}).get("annotations") or {}
    ops = patch(pod, annotations, cluster.region, gateway_url)
    if ops:
        response["patchType"] = "JSONPatch"
        response["patch"] = base64.b64encode(json.dumps(ops).encode()).decode()
    return response


def gateway_url_for_pods() -> str:
    """Return the IAM gateway's address as pods see it."""
    return f"http://{host_address()}:{ports.IAM_GATEWAY}"
