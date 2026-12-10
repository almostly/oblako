"""IRSA end to end through the IAM gateway, against moto.

A service-account token from an oblako issuer is exchanged for role credentials
the way a pod's SDK does it (``AWS_ROLE_ARN`` + ``AWS_WEB_IDENTITY_TOKEN_FILE``),
and those credentials reach only what the role's policy allows.
"""

from __future__ import annotations

import json
import uuid

import boto3
import pytest
from botocore.exceptions import ClientError

from oblako.engines.iam import oidc

PORT = 18019
GATEWAY = f"http://localhost:{PORT}"
MOTO = "http://localhost:5500"


def _moto_up() -> bool:
    import urllib.request

    try:
        urllib.request.urlopen(f"{MOTO}/moto-api/", timeout=1)
        return True
    except Exception:
        return False


pytestmark = pytest.mark.skipif(not _moto_up(), reason="needs moto on :5500")


def _moto(service):
    return boto3.client(
        service,
        endpoint_url=MOTO,
        region_name="us-east-1",
        aws_access_key_id="test",
        aws_secret_access_key="test",
    )


@pytest.fixture(scope="module")
def env(tmp_path_factory):
    """Gateway on a test port, its own IAM state dir and admin profile."""
    root = tmp_path_factory.mktemp("iam")
    creds = root / "credentials"
    creds.write_text(
        "[oblako]\naws_access_key_id = OBLAKOADMINTEST\n"
        "aws_secret_access_key = admin-secret\n"
    )
    mp = pytest.MonkeyPatch()
    mp.setenv("OBLAKO_IAM_DIR", str(root / "state"))
    mp.setenv("AWS_SHARED_CREDENTIALS_FILE", str(creds))
    mp.setenv("OBLAKO_MOTO_ENDPOINT", MOTO)
    from oblako.engines.iam_gateway import start_in_thread

    start_in_thread(PORT)
    yield root
    mp.undo()


@pytest.fixture(scope="module")
def irsa(env):
    """An issuer, its IAM OIDC provider, and a role one service account may assume."""
    n = uuid.uuid4().hex[:8]
    issuer = oidc.create("us-east-1")
    iam, sm = _moto("iam"), _moto("secretsmanager")
    provider = iam.create_open_id_connect_provider(
        Url=issuer.url, ClientIDList=["sts.amazonaws.com"], ThumbprintList=["0" * 40]
    )["OpenIDConnectProviderArn"]
    readable = sm.create_secret(Name=f"app/{n}/db", SecretString="s3cret")["ARN"]
    hidden = sm.create_secret(Name=f"ops/{n}/root", SecretString="nope")["ARN"]
    trust = {
        "Version": "2012-10-17",
        "Statement": [
            {
                "Effect": "Allow",
                "Principal": {"Federated": provider},
                "Action": "sts:AssumeRoleWithWebIdentity",
                "Condition": {
                    "StringEquals": {
                        f"{issuer.host_path}:sub": "system:serviceaccount:app:reader",
                        f"{issuer.host_path}:aud": "sts.amazonaws.com",
                    }
                },
            }
        ],
    }
    role = iam.create_role(
        RoleName=f"irsa-reader-{n}", AssumeRolePolicyDocument=json.dumps(trust)
    )["Role"]["Arn"]
    iam.put_role_policy(
        RoleName=f"irsa-reader-{n}",
        PolicyName="read-app-secrets",
        PolicyDocument=json.dumps(
            {
                "Version": "2012-10-17",
                "Statement": [
                    {
                        "Effect": "Allow",
                        "Action": "secretsmanager:GetSecretValue",
                        "Resource": f"arn:aws:secretsmanager:*:*:secret:app/{n}/*",
                    }
                ],
            }
        ),
    )
    yield {
        "issuer": issuer,
        "role": role,
        "readable": readable,
        "hidden": hidden,
        "provider": provider,
    }
    iam.delete_open_id_connect_provider(OpenIDConnectProviderArn=provider)
    iam.delete_role_policy(RoleName=f"irsa-reader-{n}", PolicyName="read-app-secrets")
    iam.delete_role(RoleName=f"irsa-reader-{n}")
    for arn in (readable, hidden):
        sm.delete_secret(SecretId=arn, ForceDeleteWithoutRecovery=True)
    oidc.delete(issuer.url)


def _pod_session(tmp_path, irsa, sa="reader", monkeypatch=None) -> boto3.Session:
    """A boto3 session configured like a pod the IRSA webhook mutated."""
    token = oidc.service_account_token(irsa["issuer"], "app", sa)
    path = tmp_path / "token"
    path.write_text(token)
    monkeypatch.setenv("AWS_ROLE_ARN", irsa["role"])
    monkeypatch.setenv("AWS_WEB_IDENTITY_TOKEN_FILE", str(path))
    monkeypatch.setenv("AWS_ROLE_SESSION_NAME", "pod-1")
    monkeypatch.setenv("AWS_ENDPOINT_URL", GATEWAY)
    for var in ("AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY", "AWS_SESSION_TOKEN"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv("AWS_CONFIG_FILE", str(tmp_path / "no-config"))
    monkeypatch.setenv("AWS_SHARED_CREDENTIALS_FILE", str(tmp_path / "no-creds"))
    monkeypatch.delenv("AWS_PROFILE", raising=False)
    return boto3.Session(region_name="us-east-1")


def test_pod_reads_only_what_its_role_allows(tmp_path, irsa, monkeypatch):
    pod = _pod_session(tmp_path, irsa, monkeypatch=monkeypatch)
    who = pod.client("sts").get_caller_identity()
    assert who["Arn"].endswith(f":assumed-role/{irsa['role'].rsplit('/', 1)[1]}/pod-1")
    sm = pod.client("secretsmanager")
    assert sm.get_secret_value(SecretId=irsa["readable"])["SecretString"] == "s3cret"
    with pytest.raises(ClientError) as err:
        sm.get_secret_value(SecretId=irsa["hidden"])
    assert err.value.response["Error"]["Code"] == "AccessDeniedException"
    assert "secretsmanager:GetSecretValue" in err.value.response["Error"]["Message"]
    with pytest.raises(ClientError) as err:
        pod.client("iam").list_roles()
    assert err.value.response["Error"]["Code"] == "AccessDenied"


def test_other_service_account_is_refused(tmp_path, irsa, monkeypatch):
    pod = _pod_session(tmp_path, irsa, sa="writer", monkeypatch=monkeypatch)
    with pytest.raises(ClientError) as err:
        pod.client("sts").get_caller_identity()
    assert err.value.response["Error"]["Code"] == "AccessDenied"


def test_forged_token_is_refused(env, irsa):
    other = oidc.create("us-east-1")  # a key IAM has no provider for
    token = oidc.service_account_token(other, "app", "reader")
    oidc.delete(other.url)
    sts = boto3.client("sts", endpoint_url=GATEWAY, region_name="us-east-1")
    with pytest.raises(ClientError) as err:
        sts.assume_role_with_web_identity(
            RoleArn=irsa["role"], RoleSessionName="x1", WebIdentityToken=token
        )
    assert err.value.response["Error"]["Code"] == "InvalidIdentityToken"
    good = oidc.service_account_token(irsa["issuer"], "app", "reader")
    head, body, sig = good.split(".")
    tampered = f"{head}.{body}.{sig[:-4]}AAAA"
    with pytest.raises(ClientError) as err:
        sts.assume_role_with_web_identity(
            RoleArn=irsa["role"], RoleSessionName="x1", WebIdentityToken=tampered
        )
    assert err.value.response["Error"]["Code"] == "InvalidIdentityToken"


def test_unknown_keys_and_bad_signatures_are_refused(env, irsa):
    sm = boto3.client(
        "secretsmanager",
        endpoint_url=GATEWAY,
        region_name="us-east-1",
        aws_access_key_id="test",
        aws_secret_access_key="test",
    )
    with pytest.raises(ClientError) as err:
        sm.get_secret_value(SecretId=irsa["readable"])
    assert err.value.response["Error"]["Code"] == "UnrecognizedClientException"

    sts = boto3.client("sts", endpoint_url=GATEWAY, region_name="us-east-1")
    token = oidc.service_account_token(irsa["issuer"], "app", "reader")
    creds = sts.assume_role_with_web_identity(
        RoleArn=irsa["role"], RoleSessionName="x2", WebIdentityToken=token
    )["Credentials"]
    wrong_secret = boto3.client(
        "secretsmanager",
        endpoint_url=GATEWAY,
        region_name="us-east-1",
        aws_access_key_id=creds["AccessKeyId"],
        aws_secret_access_key="not-the-secret",
        aws_session_token=creds["SessionToken"],
    )
    with pytest.raises(ClientError) as err:
        wrong_secret.get_secret_value(SecretId=irsa["readable"])
    assert err.value.response["Error"]["Code"] == "SignatureDoesNotMatch"


def test_admin_profile_keys_pass_through(env, irsa):
    iam = boto3.client(
        "iam",
        endpoint_url=GATEWAY,
        region_name="us-east-1",
        aws_access_key_id="OBLAKOADMINTEST",
        aws_secret_access_key="admin-secret",
    )
    assert (
        iam.get_role(RoleName=irsa["role"].rsplit("/", 1)[1])["Role"]["Arn"]
        == irsa["role"]
    )
