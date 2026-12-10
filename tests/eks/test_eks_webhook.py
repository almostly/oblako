"""The pod identity webhook's patch, as AWS's webhook makes it."""

from oblako.engines.eks_control import webhook

ROLE = "arn:aws:iam::123456789012:role/reader"
GATEWAY = "http://host.docker.internal:8019"


def _apply(pod, ops):
    """Apply the add-only JSON patch the webhook returns."""
    for op in ops:
        assert op["op"] == "add"
        parts = op["path"].strip("/").split("/")
        target = pod
        for part in parts[:-1]:
            target = target[int(part)] if isinstance(target, list) else target[part]
        last = parts[-1]
        if last == "-":
            target.append(op["value"])
        else:
            target[last] = op["value"]
    return pod


def _pod(**container):
    return {"spec": {"containers": [{"name": "app", "image": "x", **container}]}}


def test_no_role_no_patch():
    assert webhook.patch(_pod(), {}, "us-east-1", GATEWAY) == []


def test_role_gets_token_env_and_gateway():
    pod = _apply(
        _pod(),
        webhook.patch(_pod(), {webhook.ROLE_ANNOTATION: ROLE}, "eu-west-1", GATEWAY),
    )
    container = pod["spec"]["containers"][0]
    env = {e["name"]: e["value"] for e in container["env"]}
    assert env["AWS_ROLE_ARN"] == ROLE
    assert env["AWS_WEB_IDENTITY_TOKEN_FILE"] == f"{webhook.TOKEN_DIR}/token"
    assert env["AWS_REGION"] == "eu-west-1"
    assert env["AWS_ENDPOINT_URL"] == GATEWAY
    assert container["volumeMounts"] == [
        {"name": webhook.VOLUME, "mountPath": webhook.TOKEN_DIR, "readOnly": True}
    ]
    token = pod["spec"]["volumes"][0]["projected"]["sources"][0]["serviceAccountToken"]
    assert token == {
        "audience": "sts.amazonaws.com",
        "expirationSeconds": 86400,
        "path": "token",
    }


def test_existing_env_volumes_and_annotations_are_kept():
    pod = _pod(
        env=[
            {"name": "AWS_ENDPOINT_URL", "value": "http://mine"},
            {"name": "A", "value": "1"},
        ],
        volumeMounts=[{"name": "data", "mountPath": "/data"}],
    )
    pod["spec"]["volumes"] = [{"name": "data", "emptyDir": {}}]
    annotations = {
        webhook.ROLE_ANNOTATION: ROLE,
        webhook.AUDIENCE_ANNOTATION: "custom",
        webhook.EXPIRATION_ANNOTATION: "3600",
    }
    pod = _apply(pod, webhook.patch(pod, annotations, "us-east-1", GATEWAY))
    container = pod["spec"]["containers"][0]
    env = {e["name"]: e["value"] for e in container["env"]}
    assert env["AWS_ENDPOINT_URL"] == "http://mine" and env["A"] == "1"
    assert [m["name"] for m in container["volumeMounts"]] == ["data", webhook.VOLUME]
    token = pod["spec"]["volumes"][1]["projected"]["sources"][0]["serviceAccountToken"]
    assert token["audience"] == "custom" and token["expirationSeconds"] == 3600


def test_pod_that_already_has_a_role_is_left_alone():
    pod = _pod(env=[{"name": "AWS_ROLE_ARN", "value": "other"}])
    assert (
        webhook.patch(pod, {webhook.ROLE_ANNOTATION: ROLE}, "us-east-1", GATEWAY) == []
    )


def test_registration_points_at_this_machine(tmp_path, monkeypatch):
    monkeypatch.setenv("OBLAKO_EKS_DIR", str(tmp_path))
    _, _, ca = webhook.ensure_tls("host.docker.internal")
    config = webhook.configuration("demo", ca, host="host.docker.internal")
    hook = config["webhooks"][0]
    assert (
        hook["clientConfig"]["url"] == "https://host.docker.internal:8024/mutate/demo"
    )
    assert hook["failurePolicy"] == "Ignore"


def test_certificate_is_reissued_for_a_new_host_address(tmp_path, monkeypatch):
    monkeypatch.setenv("OBLAKO_EKS_DIR", str(tmp_path))
    cert, _, ca_desktop = webhook.ensure_tls("host.docker.internal")
    assert webhook._covers(cert, "host.docker.internal")
    assert not webhook._covers(cert, "172.17.0.1")
    cert, _, ca_linux = webhook.ensure_tls("172.17.0.1")
    assert webhook._covers(cert, "172.17.0.1")
    assert ca_linux != ca_desktop
