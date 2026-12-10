"""kubectl's IAM sign-in: get-token tokens, access entries and aws-auth."""

from __future__ import annotations

import base64
import datetime as dt

import boto3
import pytest

from oblako.engines.eks_control import access, authenticator, clusters

ADMIN = ("OBLAKOADMINAUTH", "admin-secret")
ACCOUNT = "123456789012"
ROOT = f"arn:aws:iam::{ACCOUNT}:root"


def get_token(cluster: str, key=ADMIN, token=None, when=None, action=None) -> str:
    """Build a token as `aws eks get-token` does: presigned GetCallerIdentity."""
    session = boto3.Session(
        aws_access_key_id=key[0],
        aws_secret_access_key=key[1],
        aws_session_token=token,
        region_name="us-east-1",
    )
    sts = session.client("sts", endpoint_url="http://localhost:5500")

    def add_header(request, **_):
        request.headers["x-k8s-aws-id"] = cluster

    sts.meta.events.register("before-sign.sts.GetCallerIdentity", add_header)
    if when is not None:
        import botocore.auth

        original = botocore.auth.datetime.datetime

        class Frozen(original):
            @classmethod
            def utcnow(cls):
                return when.replace(tzinfo=None)

            @classmethod
            def now(cls, tz=None):
                return when if tz else when.replace(tzinfo=None)

        botocore.auth.datetime.datetime = Frozen
        try:
            url = sts.generate_presigned_url(
                action or "get_caller_identity",
                Params={},
                ExpiresIn=60,
                HttpMethod="GET",
            )
        finally:
            botocore.auth.datetime.datetime = original
    else:
        url = sts.generate_presigned_url(
            action or "get_caller_identity",
            Params={},
            ExpiresIn=60,
            HttpMethod="GET",
        )
    return "k8s-aws-v1." + base64.urlsafe_b64encode(url.encode()).decode().rstrip("=")


@pytest.fixture
def env(tmp_path, monkeypatch):
    creds = tmp_path / "credentials"
    creds.write_text(
        f"[oblako]\naws_access_key_id = {ADMIN[0]}\naws_secret_access_key = {ADMIN[1]}\n"
    )
    monkeypatch.setenv("AWS_SHARED_CREDENTIALS_FILE", str(creds))
    monkeypatch.setenv("OBLAKO_IAM_DIR", str(tmp_path / "iam"))
    monkeypatch.setenv("OBLAKO_EKS_DIR", str(tmp_path / "eks"))
    monkeypatch.setenv("OBLAKO_ACCOUNT_ID", ACCOUNT)
    return tmp_path


# -----------------------------------------------------------------------------------------------
# Tokens
# -----------------------------------------------------------------------------------------------


def test_admin_token_verifies_for_its_cluster(env):
    caller = authenticator.verify(get_token("demo"), "demo")
    assert caller.arn == ROOT and caller.account == ACCOUNT


def test_token_for_another_cluster_is_refused(env):
    with pytest.raises(authenticator.TokenRejected):
        authenticator.verify(get_token("other"), "demo")


def test_unknown_keys_are_refused(env):
    with pytest.raises(authenticator.TokenRejected, match="didn't issue"):
        authenticator.verify(get_token("demo", key=("test", "test")), "demo")


def test_wrong_secret_is_refused(env):
    with pytest.raises(authenticator.TokenRejected, match="SignatureDoesNotMatch"):
        authenticator.verify(get_token("demo", key=(ADMIN[0], "guess")), "demo")


def test_token_lives_fifteen_minutes(env):
    now = dt.datetime.now(dt.timezone.utc)
    fresh = get_token("demo", when=now - dt.timedelta(minutes=10))
    assert authenticator.verify(fresh, "demo").arn == ROOT  # past X-Amz-Expires=60
    stale = get_token("demo", when=now - dt.timedelta(minutes=20))
    with pytest.raises(authenticator.TokenRejected):
        authenticator.verify(stale, "demo")


def test_only_get_caller_identity(env):
    with pytest.raises(authenticator.TokenRejected, match="GetCallerIdentity"):
        authenticator.verify(get_token("demo", action="get_session_token"), "demo")
    with pytest.raises(authenticator.TokenRejected):
        authenticator.verify("k8s-aws-v1.!!!", "demo")
    with pytest.raises(authenticator.TokenRejected):
        authenticator.verify("eyJhbGciOi.not.ours", "demo")


def test_role_session_token(env):
    from oblako.engines.iam import sessions

    session = sessions.mint(
        role_arn=f"arn:aws:iam::{ACCOUNT}:role/dev",
        role_id="AROAEXAMPLE",
        session_name="alice",
        duration=900,
        source="assume-role",
    )
    key = (session.access_key_id, session.secret_access_key)
    caller = authenticator.verify(
        get_token("demo", key=key, token=session.session_token), "demo"
    )
    assert caller.arn == f"arn:aws:sts::{ACCOUNT}:assumed-role/dev/alice"
    with pytest.raises(authenticator.TokenRejected, match="session token"):
        authenticator.verify(get_token("demo", key=key, token="forged"), "demo")


# -----------------------------------------------------------------------------------------------
# Access entries and aws-auth
# -----------------------------------------------------------------------------------------------


@pytest.fixture
def cluster(env, monkeypatch):
    c = clusters.Cluster(name="demo", region="us-east-1", issuer="https://x/id/1")
    c.save()
    monkeypatch.setattr(access, "sync_bindings", lambda cluster: None)
    monkeypatch.setattr(
        access, "aws_auth", lambda cluster: {"mapRoles": [], "mapUsers": []}
    )
    return c


DEV = f"arn:aws:iam::{ACCOUNT}:role/dev"
DEV_SESSION = f"arn:aws:sts::{ACCOUNT}:assumed-role/dev/alice"


def test_config_map_mode_is_the_default_and_refuses_entries(cluster):
    assert access.configure(cluster, None, ROOT)["authenticationMode"] == "CONFIG_MAP"
    with pytest.raises(access.AccessError) as err:
        access.call("CreateAccessEntry", "demo", {"principalArn": DEV})
    assert err.value.code == "InvalidRequestException"
    # the creator is an admin, through system:masters
    assert access.identity(cluster, ROOT, ACCOUNT)["groups"] == ["system:masters"]
    assert access.identity(cluster, DEV_SESSION, ACCOUNT) is None


def test_access_entry_gives_username_groups_and_policy_group(cluster):
    access.configure(cluster, {"authenticationMode": "API"}, ROOT)
    entries = access.call("ListAccessEntries", "demo", {})["accessEntries"]
    assert entries == [ROOT]  # the creator's admin entry
    access.call(
        "CreateAccessEntry", "demo", {"principalArn": DEV, "kubernetesGroups": ["devs"]}
    )
    access.call(
        "AssociateAccessPolicy",
        "demo",
        {
            "principalArn": DEV,
            "policyArn": access.POLICY_PREFIX + "AmazonEKSViewPolicy",
            "accessScope": {"type": "namespace", "namespaces": ["app"]},
        },
    )
    who = access.identity(cluster, DEV_SESSION, ACCOUNT)
    assert who["username"] == DEV_SESSION  # {{SessionName}} filled in
    assert who["groups"] == ["devs", access.entry_group(DEV)]
    found = access.bindings(access.load(cluster))
    view = [b for b in found if b["roleRef"]["name"] == "view"]
    assert (
        view[0]["kind"] == "RoleBinding" and view[0]["metadata"]["namespace"] == "app"
    )
    admin = [b for b in found if b["roleRef"]["name"] == "cluster-admin"]
    assert admin[0]["kind"] == "ClusterRoleBinding"
    assert admin[0]["subjects"][0]["name"] == access.entry_group(ROOT)
    # API mode ignores aws-auth: an unmapped role has no access
    other = f"arn:aws:sts::{ACCOUNT}:assumed-role/ops/bob"
    assert access.identity(cluster, other, ACCOUNT) is None


def test_entry_errors_match_eks(cluster):
    access.configure(cluster, {"authenticationMode": "API"}, None)
    access.call("CreateAccessEntry", "demo", {"principalArn": DEV})
    with pytest.raises(access.AccessError) as err:
        access.call("CreateAccessEntry", "demo", {"principalArn": DEV})
    assert err.value.code == "ResourceInUseException"
    with pytest.raises(access.AccessError) as err:
        access.call("DescribeAccessEntry", "demo", {"principalArn": DEV + "x"})
    assert err.value.status == 404
    with pytest.raises(access.AccessError) as err:
        access.call(
            "AssociateAccessPolicy",
            "demo",
            {
                "principalArn": DEV,
                "policyArn": "arn:aws:iam::aws:policy/AdministratorAccess",
                "accessScope": {"type": "cluster"},
            },
        )
    assert err.value.code == "InvalidParameterException"
    with pytest.raises(access.AccessError) as err:
        access.call("ListAccessEntries", "nope", {})
    assert err.value.code == "ResourceNotFoundException"


def test_aws_auth_mapping_with_templates(cluster, monkeypatch):
    access.configure(cluster, {"authenticationMode": "API_AND_CONFIG_MAP"}, None)
    monkeypatch.setattr(
        access,
        "aws_auth",
        lambda cluster: {
            "mapRoles": [
                {
                    "rolearn": DEV,
                    "username": "dev:{{SessionName}}",
                    "groups": ["system:masters"],
                }
            ],
            "mapUsers": [],
        },
    )
    who = access.identity(cluster, DEV_SESSION, ACCOUNT)
    assert who == {"username": "dev:alice", "groups": ["system:masters"]}
    # an access entry wins over aws-auth
    access.call("CreateAccessEntry", "demo", {"principalArn": DEV, "username": "entry"})
    assert access.identity(cluster, DEV_SESSION, ACCOUNT)["username"] == "entry"


def test_mode_moves_one_way_and_gives_the_creator_an_entry(cluster):
    access.configure(cluster, None, ROOT)  # CONFIG_MAP
    update = access.update_mode("demo", {"authenticationMode": "API_AND_CONFIG_MAP"})
    assert update["update"]["type"] == "AccessConfigUpdate"
    assert ROOT in access.load(cluster)["entries"]
    with pytest.raises(access.AccessError):
        access.update_mode("demo", {"authenticationMode": "CONFIG_MAP"})


def test_list_access_policies():
    names = {
        p["name"] for p in access.call("ListAccessPolicies", None, {})["accessPolicies"]
    }
    assert names == set(access.POLICIES)
