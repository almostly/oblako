"""The kind cluster behind each EKS cluster, and its OIDC issuer.

``CreateCluster`` records the cluster in moto, then starts a kind cluster
(``oblako-eks-<name>``) in the background. The cluster's kube-apiserver signs
service-account tokens with the key of a new oblako OIDC issuer
(``https://oidc.eks.<region>.amazonaws.com/id/<ID>``, see
``oblako.engines.iam.oidc``): kubeadm finds that key mounted as its own
``sa.key``, and ``--service-account-issuer`` names the issuer. So a token the
kubelet projects into a pod is one oblako's STS can verify.

Once the cluster is up, the pod identity webhook is registered (see
``webhook``), and the cluster reports ACTIVE with the kind API server's
endpoint and CA. State lives in ``~/.oblako/eks/<name>/``: ``cluster.json``,
``kind.yaml`` and the admin ``kubeconfig``.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import threading
from dataclasses import asdict, dataclass
from pathlib import Path

import yaml

from oblako.engines.iam import oidc

KIND_PREFIX = "oblako-eks-"
_lock = threading.Lock()
_threads: dict[str, threading.Thread] = {}


def state_dir() -> Path:
    """Return the directory oblako keeps EKS state in (``OBLAKO_EKS_DIR`` overrides)."""
    return Path(os.environ.get("OBLAKO_EKS_DIR") or Path.home() / ".oblako" / "eks")


@dataclass
class Cluster:
    """One EKS cluster's local state."""

    name: str
    region: str
    issuer: str
    status: str = "CREATING"  # CREATING, ACTIVE, DELETING, FAILED
    endpoint: str = ""
    certificate_authority: str = ""  # base64 PEM, as EKS gives it
    error: str = ""

    @property
    def kind_name(self) -> str:
        """Return the kind cluster's name."""
        return KIND_PREFIX + self.name

    @property
    def directory(self) -> Path:
        """Return the cluster's state directory."""
        return state_dir() / self.name

    @property
    def kubeconfig(self) -> Path:
        """Return the cluster's admin kubeconfig."""
        return self.directory / "kubeconfig"

    def save(self) -> None:
        """Write the cluster's state."""
        self.directory.mkdir(parents=True, exist_ok=True)
        (self.directory / "cluster.json").write_text(json.dumps(asdict(self)))


def load(name: str) -> Cluster | None:
    """Return a cluster's state, or None if oblako never created it."""
    path = state_dir() / name / "cluster.json"
    if not path.exists():
        return None
    try:
        return Cluster(**json.loads(path.read_text()))
    except (ValueError, TypeError):
        return None


ISSUER_TAG = "oblako:oidc-issuer"


def issuer_base(tags: dict | None) -> str | None:
    """Return where a new cluster's issuer lives: None for EKS's form, or a base URL.

    The ``oblako:oidc-issuer`` tag on CreateCluster chooses, then the
    ``OBLAKO_OIDC_ISSUER`` variable: ``eks`` (the default) gives
    ``https://oidc.eks.<region>.amazonaws.com/id/<ID>``, which oblako verifies
    tokens against without fetching it; ``local`` gives
    ``https://localhost:8024/id/<ID>``, served by the EKS engine, so tools that
    fetch the issuer work.
    """
    from oblako import ports

    choice = (
        (tags or {}).get(ISSUER_TAG) or os.environ.get("OBLAKO_OIDC_ISSUER") or "eks"
    )
    choice = choice.strip().lower()
    if choice == "local":
        return f"https://localhost:{ports.EKS_WEBHOOK}"
    if choice != "eks":
        raise ValueError(
            f"{ISSUER_TAG} / OBLAKO_OIDC_ISSUER must be 'eks' or 'local', not {choice!r}"
        )
    return None


def all_clusters() -> list[Cluster]:
    """Return every cluster oblako has state for."""
    root = state_dir()
    if not root.is_dir():
        return []
    found = (load(path.parent.name) for path in sorted(root.glob("*/cluster.json")))
    return [c for c in found if c is not None]


def kind_binary() -> str:
    """Return the kind executable, or raise if it isn't installed."""
    found = os.environ.get("OBLAKO_KIND") or shutil.which("kind")
    if not found:
        raise RuntimeError(
            "kind is not installed; EKS clusters run on kind "
            "(https://kind.sigs.k8s.io, e.g. `brew install kind`)"
        )
    return found


AUTHN_DIR = "/etc/kubernetes/oblako"  # in the node and the API server's pod


def authn_config(cluster: Cluster, host: str, port: int, ca_pem: bytes) -> dict:
    """Return the API server's token webhook configuration (a kubeconfig).

    The API server sends every bearer token it can't check itself (not a
    service-account token) to oblako's authenticator, which accepts
    ``aws eks get-token`` tokens (see ``authenticator`` and ``access``).
    """
    import base64

    return {
        "apiVersion": "v1",
        "kind": "Config",
        "clusters": [
            {
                "name": "oblako",
                "cluster": {
                    "server": f"https://{host}:{port}/authenticate/{cluster.name}",
                    "certificate-authority-data": base64.b64encode(ca_pem).decode(),
                },
            }
        ],
        "users": [{"name": "kube-apiserver", "user": {}}],
        "contexts": [
            {
                "name": "oblako",
                "context": {"cluster": "oblako", "user": "kube-apiserver"},
            }
        ],
        "current-context": "oblako",
    }


def kind_config(cluster: Cluster, issuer: oidc.Issuer) -> dict:
    """Return the kind configuration for an EKS cluster.

    The API server signs service-account tokens with the issuer's key, and sends
    other bearer tokens to oblako's authenticator (``authn/authn.yaml`` in the
    cluster's directory, mounted into the node and the API server's pod).
    """
    return {
        "kind": "Cluster",
        "apiVersion": "kind.x-k8s.io/v1alpha4",
        "nodes": [
            {
                "role": "control-plane",
                "extraMounts": [
                    {
                        "hostPath": str(issuer.private_key_file),
                        "containerPath": "/etc/kubernetes/pki/sa.key",
                        "readOnly": True,
                    },
                    {
                        "hostPath": str(issuer.public_key_file),
                        "containerPath": "/etc/kubernetes/pki/sa.pub",
                        "readOnly": True,
                    },
                    {
                        "hostPath": str(cluster.directory / "authn"),
                        "containerPath": AUTHN_DIR,
                        "readOnly": True,
                    },
                ],
                "labels": {
                    "eks.amazonaws.com/cluster": cluster.name,
                },
            }
        ],
        "kubeadmConfigPatches": [
            yaml.safe_dump(
                {
                    "kind": "ClusterConfiguration",
                    "apiServer": {
                        "extraArgs": {
                            "service-account-issuer": issuer.url,
                            "authentication-token-webhook-config-file": (
                                f"{AUTHN_DIR}/authn.yaml"
                            ),
                            "authentication-token-webhook-version": "v1",
                        },
                        "extraVolumes": [
                            {
                                "name": "oblako-authn",
                                "hostPath": AUTHN_DIR,
                                "mountPath": AUTHN_DIR,
                                "readOnly": True,
                                "pathType": "Directory",
                            }
                        ],
                    },
                }
            )
        ],
    }


def _run(args: list[str], timeout: float = 600) -> str:
    """Run a command; raise with its output if it fails."""
    done = subprocess.run(
        args, capture_output=True, text=True, timeout=timeout, check=False
    )
    if done.returncode != 0:
        tail = (done.stderr or done.stdout).strip().splitlines()[-5:]
        raise RuntimeError(f"{args[0]} {args[1]} failed: {' '.join(tail)}")
    return done.stdout


def _endpoint_and_ca(kubeconfig: Path) -> tuple[str, str]:
    """Return the API server URL and base64 CA from a kubeconfig."""
    doc = yaml.safe_load(kubeconfig.read_text())
    cluster = doc["clusters"][0]["cluster"]
    return cluster["server"], cluster["certificate-authority-data"]


def _provision(cluster: Cluster, on_ready) -> None:
    """Create the kind cluster, register the webhook, and mark the cluster ACTIVE."""
    try:
        issuer = oidc.find(cluster.issuer)
        if issuer is None:
            raise RuntimeError(f"no key for issuer {cluster.issuer}")
        from oblako import ports

        from . import webhook

        host = webhook.host_address()
        _, _, ca_pem = webhook.ensure_tls(host)
        authn = cluster.directory / "authn"
        authn.mkdir(parents=True, exist_ok=True)
        (authn / "authn.yaml").write_text(
            yaml.safe_dump(authn_config(cluster, host, ports.EKS_WEBHOOK, ca_pem))
        )
        config_file = cluster.directory / "kind.yaml"
        config_file.write_text(yaml.safe_dump(kind_config(cluster, issuer)))
        _run(
            [
                kind_binary(),
                "create",
                "cluster",
                "--name",
                cluster.kind_name,
                "--config",
                str(config_file),
                "--kubeconfig",
                str(cluster.kubeconfig),
                "--wait",
                "120s",
            ]
        )
        cluster.kubeconfig.chmod(0o600)
        on_ready(cluster)
        cluster.endpoint, cluster.certificate_authority = _endpoint_and_ca(
            cluster.kubeconfig
        )
        cluster.status = "ACTIVE"
    except Exception as err:  # kind missing, Docker down, image pull failed
        cluster.status = "FAILED"
        cluster.error = str(err)
    cluster.save()


def create(name: str, region: str, on_ready, issuer_base: str | None = None) -> Cluster:
    """Record a new cluster and start its kind cluster in the background.

    ``issuer_base`` puts the cluster's OIDC issuer under an address oblako serves
    (see :func:`issuer_base`); without it the issuer has EKS's form.
    """
    with _lock:
        existing = load(name)
        if existing is not None and existing.status != "FAILED":
            return existing
        issuer = oidc.create(region, base=issuer_base)
        cluster = Cluster(name=name, region=region, issuer=issuer.url)
        cluster.save()
        thread = threading.Thread(
            target=_provision, args=(cluster, on_ready), daemon=True
        )
        _threads[name] = thread
        thread.start()
    return cluster


def delete(name: str) -> None:
    """Delete the kind cluster, the issuer's key and the local state."""
    cluster = load(name)
    if cluster is None:
        return
    cluster.status = "DELETING"
    cluster.save()
    try:
        _run([kind_binary(), "delete", "cluster", "--name", cluster.kind_name])
    except Exception:
        pass  # already gone, or kind missing: nothing to delete
    oidc.delete(cluster.issuer)
    shutil.rmtree(cluster.directory, ignore_errors=True)


def wait(name: str, timeout: float | None = None) -> Cluster | None:
    """Wait for a cluster's background provisioning (for tests and the CLI)."""
    thread = _threads.get(name)
    if thread is not None:
        thread.join(timeout)
    return load(name)


def describe(cluster: Cluster, moto_cluster: dict) -> dict:
    """Return moto's DescribeCluster answer with the real cluster's details."""
    out = dict(moto_cluster)
    out["status"] = cluster.status
    out["identity"] = {"oidc": {"issuer": cluster.issuer}}
    if cluster.endpoint:
        out["endpoint"] = cluster.endpoint
    if cluster.certificate_authority:
        out["certificateAuthority"] = {"data": cluster.certificate_authority}
    if cluster.error:
        out.setdefault("health", {})["issues"] = [
            {"code": "ClusterUnreachable", "message": cluster.error}
        ]
    return out
