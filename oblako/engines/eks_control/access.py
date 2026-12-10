"""Who an IAM identity is inside a cluster: EKS access entries and the aws-auth ConfigMap.

EKS decides which Kubernetes user and groups an IAM principal gets in one of two
ways, chosen by the cluster's ``accessConfig.authenticationMode``:

* **Access entries** (``API``, ``API_AND_CONFIG_MAP``): the EKS API records each
  principal's entry (``CreateAccessEntry``), with a username, Kubernetes groups
  and associated access policies (``AssociateAccessPolicy``).
* **The aws-auth ConfigMap** (``CONFIG_MAP``, ``API_AND_CONFIG_MAP``):
  ``mapRoles`` and ``mapUsers`` in ``kube-system/aws-auth``. With both modes, an
  access entry wins.

The cluster's creator is an admin when ``bootstrapClusterCreatorAdminPermissions``
is true (the default): with access entries it gets an entry with
``AmazonEKSClusterAdminPolicy``, with the ConfigMap only it is mapped to
``system:masters``, as EKS does.

On EKS an access policy is enforced by EKS's own authorizer. oblako gives each
entry a group, ``oblako:access-entry:<id>``, and binds that group to the
Kubernetes role closest to each policy (``cluster-admin``, ``admin``, ``edit``,
``view``), cluster-wide or per namespace. The bindings carry the label
``oblako.eks/access-entry`` and are rewritten whenever entries change.

Entries live in ``~/.oblako/eks/<cluster>/access.json``.
"""

from __future__ import annotations

import hashlib
import json
import subprocess
import threading
import time
import uuid

import yaml

from . import clusters

POLICY_PREFIX = "arn:aws:eks::aws:cluster-access-policy/"
# access policy -> the Kubernetes ClusterRole oblako binds for it
POLICIES = {
    "AmazonEKSClusterAdminPolicy": "cluster-admin",
    "AmazonEKSAdminPolicy": "admin",
    "AmazonEKSEditPolicy": "edit",
    "AmazonEKSViewPolicy": "view",
}
MODES = ("API", "API_AND_CONFIG_MAP", "CONFIG_MAP")
MODES_ORDER = ("CONFIG_MAP", "API_AND_CONFIG_MAP", "API")  # the order EKS allows
DEFAULT_MODE = "CONFIG_MAP"  # EKS's default for clusters made through its API
LABEL = "oblako.eks/access-entry"
_lock = threading.Lock()


class AccessError(Exception):
    """An EKS API error: code, message and HTTP status."""

    def __init__(self, code: str, message: str, status: int = 400):
        """Keep the EKS error code and status with the message."""
        super().__init__(message)
        self.code = code
        self.message = message
        self.status = status


# -----------------------------------------------------------------------------------------------
# Storage
# -----------------------------------------------------------------------------------------------


def _path(cluster: clusters.Cluster):
    """Return a cluster's access entries file."""
    return cluster.directory / "access.json"


def load(cluster: clusters.Cluster) -> dict:
    """Return the cluster's access settings: mode, creator and entries."""
    path = _path(cluster)
    if not path.exists():
        return {"mode": DEFAULT_MODE, "bootstrap": True, "creator": "", "entries": {}}
    return json.loads(path.read_text())


def save(cluster: clusters.Cluster, state: dict) -> None:
    """Write the cluster's access settings."""
    cluster.directory.mkdir(parents=True, exist_ok=True)
    _path(cluster).write_text(json.dumps(state))


def configure(
    cluster: clusters.Cluster, access_config: dict | None, creator: str | None
) -> dict:
    """Record a new cluster's access configuration, and the creator's entry."""
    access_config = access_config or {}
    mode = access_config.get("authenticationMode") or DEFAULT_MODE
    if mode not in MODES:
        raise AccessError(
            "InvalidParameterException",
            f"authenticationMode must be one of {', '.join(MODES)}",
        )
    bootstrap = access_config.get("bootstrapClusterCreatorAdminPermissions", True)
    state = {
        "mode": mode,
        "bootstrap": bool(bootstrap),
        "creator": creator or "",
        "entries": {},
    }
    if creator and bootstrap and mode != "CONFIG_MAP":
        entry = _creator_entry(cluster, creator)
        state["entries"][entry["principalArn"]] = entry
    save(cluster, state)
    return access_config_response(state)


def _creator_entry(cluster: clusters.Cluster, creator: str) -> dict:
    """Return the cluster creator's admin access entry."""
    entry = _new_entry(cluster, principal_key(creator), [], None, {})
    now = time.time()
    entry["policies"] = {
        POLICY_PREFIX + "AmazonEKSClusterAdminPolicy": {
            "accessScope": {"type": "cluster", "namespaces": []},
            "associatedAt": now,
            "modifiedAt": now,
        }
    }
    return entry


def update_mode(cluster_name: str, access_config: dict) -> dict:
    """Change a cluster's authentication mode (UpdateClusterConfig), one way only.

    EKS allows CONFIG_MAP -> API_AND_CONFIG_MAP -> API and never back. Moving off
    CONFIG_MAP gives the creator its admin entry, if the cluster bootstrapped one.
    """
    cluster = _cluster(cluster_name)
    mode = access_config.get("authenticationMode")
    if mode not in MODES:
        raise AccessError(
            "InvalidParameterException",
            f"authenticationMode must be one of {', '.join(MODES)}",
        )
    with _lock:
        state = load(cluster)
        if MODES_ORDER.index(mode) < MODES_ORDER.index(state["mode"]):
            raise AccessError(
                "InvalidParameterException",
                f"Unsupported authentication mode update from {state['mode']} to {mode}",
            )
        state["mode"] = mode
        creator = state["creator"]
        if (
            mode != "CONFIG_MAP"
            and state["bootstrap"]
            and creator
            and principal_key(creator) not in state["entries"]
        ):
            entry = _creator_entry(cluster, creator)
            state["entries"][entry["principalArn"]] = entry
        save(cluster, state)
    threading.Thread(target=sync_bindings, args=(cluster,), daemon=True).start()
    now = time.time()
    return {
        "update": {
            "id": str(uuid.uuid4()),
            "status": "Successful",
            "type": "AccessConfigUpdate",
            "params": [{"type": "AuthenticationMode", "value": mode}],
            "createdAt": now,
            "errors": [],
        }
    }


def access_config_response(state: dict) -> dict:
    """Return the cluster's ``accessConfig`` as DescribeCluster gives it."""
    return {
        "bootstrapClusterCreatorAdminPermissions": state["bootstrap"],
        "authenticationMode": state["mode"],
    }


# -----------------------------------------------------------------------------------------------
# Principals
# -----------------------------------------------------------------------------------------------


def principal_key(arn: str) -> str:
    """Return the ARN an entry is keyed by: a role session maps to its role."""
    if ":assumed-role/" in arn:
        account = arn.split(":")[4]
        role = arn.split(":assumed-role/", 1)[1].split("/", 1)[0]
        return f"arn:aws:iam::{account}:role/{role}"
    return arn


def _default_username(principal_arn: str) -> str:
    """Return EKS's default username for an entry's principal."""
    if ":role/" in principal_arn:
        account = principal_arn.split(":")[4]
        role = principal_arn.rsplit("/", 1)[-1]
        return f"arn:aws:sts::{account}:assumed-role/{role}/{{{{SessionName}}}}"
    return principal_arn


def _entry_id(principal_arn: str) -> str:
    """Return a short stable id for an entry (its group and binding names use it)."""
    return hashlib.sha256(principal_arn.encode()).hexdigest()[:12]


def entry_group(principal_arn: str) -> str:
    """Return the Kubernetes group oblako binds an entry's access policies to."""
    return f"oblako:access-entry:{_entry_id(principal_arn)}"


def _new_entry(
    cluster: clusters.Cluster,
    principal_arn: str,
    groups: list,
    username: str | None,
    tags: dict,
    kind: str = "STANDARD",
) -> dict:
    """Build an access entry record."""
    if not principal_arn.startswith("arn:aws:iam::"):
        raise AccessError(
            "InvalidParameterException",
            "The principalArn must be an IAM user or role ARN.",
        )
    account = principal_arn.split(":")[4]
    name = principal_arn.rsplit("/", 1)[-1] if "/" in principal_arn else "root"
    principal_type = "role" if ":role/" in principal_arn else "user"
    now = time.time()
    return {
        "clusterName": cluster.name,
        "principalArn": principal_arn,
        "kubernetesGroups": list(groups or []),
        "accessEntryArn": (
            f"arn:aws:eks:{cluster.region}:{account}:access-entry/{cluster.name}/"
            f"{principal_type}/{account}/{name}/{uuid.uuid4()}"
        ),
        "createdAt": now,
        "modifiedAt": now,
        "tags": tags or {},
        "username": username or _default_username(principal_arn),
        "type": kind,
        "policies": {},
    }


def _public(entry: dict) -> dict:
    """Return an entry as the EKS API gives it (without its policies)."""
    return {k: v for k, v in entry.items() if k != "policies"}


# -----------------------------------------------------------------------------------------------
# The EKS API's access-entry operations
# -----------------------------------------------------------------------------------------------


def _cluster(name: str) -> clusters.Cluster:
    """Return a cluster oblako runs, or raise ResourceNotFoundException."""
    cluster = clusters.load(name)
    if cluster is None:
        raise AccessError(
            "ResourceNotFoundException", f"No cluster found for name: {name}.", 404
        )
    return cluster


def _with_api(state: dict) -> None:
    """Refuse access-entry calls on a cluster that only uses the ConfigMap."""
    if state["mode"] == "CONFIG_MAP":
        raise AccessError(
            "InvalidRequestException",
            "The cluster's authentication mode must be set to one of "
            "[API, API_AND_CONFIG_MAP] to perform this operation.",
        )


def _entry(state: dict, principal_arn: str, cluster_name: str) -> dict:
    """Return an entry, or raise ResourceNotFoundException."""
    entry = state["entries"].get(principal_arn)
    if entry is None:
        raise AccessError(
            "ResourceNotFoundException",
            f"The specified principalArn could not be found. You can view your "
            f"available access entries with 'list-access-entries' for {cluster_name}.",
            404,
        )
    return entry


def call(operation: str, cluster_name: str | None, params: dict) -> dict:
    """Answer one access-entry operation; returns its JSON output."""
    if operation == "ListAccessPolicies":
        return {
            "accessPolicies": [
                {"name": name, "arn": POLICY_PREFIX + name} for name in POLICIES
            ]
        }
    cluster = _cluster(cluster_name or "")
    with _lock:
        state = load(cluster)
        _with_api(state)
        principal = params.get("principalArn", "")
        result = _call(operation, cluster, state, principal, params)
        save(cluster, state)
    if operation in (
        "CreateAccessEntry",
        "UpdateAccessEntry",
        "DeleteAccessEntry",
        "AssociateAccessPolicy",
        "DisassociateAccessPolicy",
    ):
        threading.Thread(target=sync_bindings, args=(cluster,), daemon=True).start()
    return result


def _call(operation, cluster, state, principal, params) -> dict:
    """Run an access-entry operation against the loaded state."""
    entries = state["entries"]
    if operation == "CreateAccessEntry":
        if principal in entries:
            raise AccessError(
                "ResourceInUseException",
                "The specified access entry resource is already in use on this "
                "cluster.",
                409,
            )
        kind = params.get("type") or "STANDARD"
        if kind != "STANDARD":
            raise AccessError(
                "InvalidParameterException",
                f"oblako supports access entries of type STANDARD, not {kind}.",
            )
        entry = _new_entry(
            cluster,
            principal,
            params.get("kubernetesGroups"),
            params.get("username"),
            params.get("tags"),
        )
        entries[principal] = entry
        return {"accessEntry": _public(entry)}
    if operation == "ListAccessEntries":
        wanted = params.get("associatedPolicyArn")
        return {
            "accessEntries": sorted(
                arn
                for arn, entry in entries.items()
                if not wanted or wanted in entry["policies"]
            )
        }
    entry = _entry(state, principal, cluster.name)
    if operation == "DescribeAccessEntry":
        return {"accessEntry": _public(entry)}
    if operation == "UpdateAccessEntry":
        if "kubernetesGroups" in params:
            entry["kubernetesGroups"] = list(params["kubernetesGroups"] or [])
        if params.get("username"):
            entry["username"] = params["username"]
        entry["modifiedAt"] = time.time()
        return {"accessEntry": _public(entry)}
    if operation == "DeleteAccessEntry":
        del entries[principal]
        return {}
    if operation == "AssociateAccessPolicy":
        policy = params.get("policyArn", "")
        if policy.removeprefix(POLICY_PREFIX) not in POLICIES:
            raise AccessError(
                "InvalidParameterException",
                f"The policy {policy} is not an EKS access policy. See "
                "list-access-policies.",
            )
        scope = params.get("accessScope") or {}
        if scope.get("type") not in ("cluster", "namespace"):
            raise AccessError(
                "InvalidParameterException",
                "accessScope.type must be cluster or namespace",
            )
        now = time.time()
        previous = entry["policies"].get(policy, {})
        entry["policies"][policy] = {
            "accessScope": {
                "type": scope["type"],
                "namespaces": list(scope.get("namespaces") or []),
            },
            "associatedAt": previous.get("associatedAt", now),
            "modifiedAt": now,
        }
        return {
            "clusterName": cluster.name,
            "principalArn": principal,
            "associatedAccessPolicy": {
                "policyArn": policy,
                **entry["policies"][policy],
            },
        }
    if operation == "ListAssociatedAccessPolicies":
        return {
            "clusterName": cluster.name,
            "principalArn": principal,
            "associatedAccessPolicies": [
                {"policyArn": arn, **value} for arn, value in entry["policies"].items()
            ],
        }
    if operation == "DisassociateAccessPolicy":
        policy = params.get("policyArn", "")
        if entry["policies"].pop(policy, None) is None:
            raise AccessError(
                "ResourceNotFoundException",
                f"The policy {policy} is not associated with this access entry.",
                404,
            )
        return {}
    raise AccessError("InvalidRequestException", f"unsupported operation {operation}")


# -----------------------------------------------------------------------------------------------
# RBAC bindings for access policies
# -----------------------------------------------------------------------------------------------


def bindings(state: dict) -> list[dict]:
    """Return the ClusterRoleBindings and RoleBindings the entries' policies call for."""
    found = []
    for principal, entry in state["entries"].items():
        group = entry_group(principal)
        for policy_arn, association in entry["policies"].items():
            policy = policy_arn.removeprefix(POLICY_PREFIX)
            role = POLICIES.get(policy)
            if role is None:
                continue
            name = f"oblako-ae-{_entry_id(principal)}-{policy.lower()}"
            subjects = [
                {
                    "kind": "Group",
                    "name": group,
                    "apiGroup": "rbac.authorization.k8s.io",
                }
            ]
            role_ref = {
                "kind": "ClusterRole",
                "name": role,
                "apiGroup": "rbac.authorization.k8s.io",
            }
            metadata = {"name": name, "labels": {LABEL: _entry_id(principal)}}
            scope = association["accessScope"]
            if scope["type"] == "cluster":
                found.append(
                    {
                        "apiVersion": "rbac.authorization.k8s.io/v1",
                        "kind": "ClusterRoleBinding",
                        "metadata": metadata,
                        "subjects": subjects,
                        "roleRef": role_ref,
                    }
                )
                continue
            for namespace in scope["namespaces"]:
                found.append(
                    {
                        "apiVersion": "rbac.authorization.k8s.io/v1",
                        "kind": "RoleBinding",
                        "metadata": {**metadata, "namespace": namespace},
                        "subjects": subjects,
                        "roleRef": role_ref,
                    }
                )
    return found


def _kubectl(cluster: clusters.Cluster, *args: str, stdin: str | None = None):
    """Run kubectl against a cluster's admin kubeconfig."""
    return subprocess.run(
        ["kubectl", "--kubeconfig", str(cluster.kubeconfig), *args],
        input=stdin,
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )


def sync_bindings(cluster: clusters.Cluster) -> None:
    """Rewrite the cluster's access-policy bindings to match its entries.

    A namespace-scoped binding for a namespace that doesn't exist yet is
    created once the namespace is: run again when entries change or the EKS
    engine restarts.
    """
    if not cluster.kubeconfig.exists():
        return  # not up yet: _on_ready syncs once it is
    with _lock:
        state = load(cluster)
    wanted = bindings(state)
    _kubectl(cluster, "delete", "clusterrolebinding,rolebinding", "-A", "-l", LABEL)
    for binding in wanted:
        _kubectl(cluster, "apply", "-f", "-", stdin=json.dumps(binding))


# -----------------------------------------------------------------------------------------------
# Kubernetes identity for an authenticated IAM caller
# -----------------------------------------------------------------------------------------------


def _template(text: str, caller_arn: str, account: str) -> str:
    """Fill aws-auth's and access entries' {{...}} placeholders."""
    session = ""
    if ":assumed-role/" in caller_arn:
        session = caller_arn.rsplit("/", 1)[-1]
    return (
        text.replace("{{SessionName}}", session.replace("@", "-"))
        .replace("{{SessionNameRaw}}", session)
        .replace("{{AccountID}}", account)
    )


def aws_auth(cluster: clusters.Cluster) -> dict:
    """Read ``kube-system/aws-auth``: ``{"mapRoles": [...], "mapUsers": [...]}``."""
    done = _kubectl(
        cluster, "get", "configmap", "aws-auth", "-n", "kube-system", "-o", "json"
    )
    if done.returncode != 0:
        return {"mapRoles": [], "mapUsers": []}
    data = json.loads(done.stdout).get("data") or {}
    found = {}
    for key in ("mapRoles", "mapUsers"):
        try:
            found[key] = yaml.safe_load(data.get(key) or "[]") or []
        except yaml.YAMLError:
            found[key] = []
    return found


def identity(cluster: clusters.Cluster, caller_arn: str, account: str) -> dict | None:
    """Return the Kubernetes ``{username, groups}`` for an IAM caller, or None.

    None means the caller has no access entry and no aws-auth mapping, so the
    API server answers Unauthorized, as EKS does.
    """
    with _lock:
        state = load(cluster)
    key = principal_key(caller_arn)
    mode = state["mode"]
    if mode != "CONFIG_MAP":
        entry = state["entries"].get(key)
        if entry is not None:
            return {
                "username": _template(entry["username"], caller_arn, account),
                "groups": [*entry["kubernetesGroups"], entry_group(key)],
            }
    if mode == "API":
        return None
    if (
        state["bootstrap"]
        and state["creator"]
        and key == principal_key(state["creator"])
    ):
        return {"username": caller_arn, "groups": ["system:masters"]}
    mapping = aws_auth(cluster)
    for item in mapping["mapRoles"]:
        if (
            isinstance(item, dict)
            and principal_key(str(item.get("rolearn", ""))) == key
        ):
            return {
                "username": _template(
                    str(item.get("username") or caller_arn), caller_arn, account
                ),
                "groups": [str(g) for g in item.get("groups") or []],
            }
    for item in mapping["mapUsers"]:
        if isinstance(item, dict) and str(item.get("userarn", "")) == key:
            return {
                "username": _template(
                    str(item.get("username") or caller_arn), caller_arn, account
                ),
                "groups": [str(g) for g in item.get("groups") or []],
            }
    return None
