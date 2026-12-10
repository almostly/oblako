"""Where an EKS cluster's OIDC issuer lives, and the HTTPS app that serves it."""

import pytest
from starlette.testclient import TestClient

from oblako.engines.eks_control.app import create_webhook_app
from oblako.engines.eks_control import clusters
from oblako.engines.iam import oidc


def test_issuer_base_defaults_to_eks_form(monkeypatch):
    monkeypatch.delenv("OBLAKO_OIDC_ISSUER", raising=False)
    assert clusters.issuer_base(None) is None
    assert clusters.issuer_base({"team": "x"}) is None


def test_issuer_base_from_tag_or_environment(monkeypatch):
    monkeypatch.delenv("OBLAKO_OIDC_ISSUER", raising=False)
    assert (
        clusters.issuer_base({clusters.ISSUER_TAG: "local"}) == "https://localhost:8024"
    )
    monkeypatch.setenv("OBLAKO_OIDC_ISSUER", "local")
    assert clusters.issuer_base(None) == "https://localhost:8024"
    # the tag wins over the environment
    assert clusters.issuer_base({clusters.ISSUER_TAG: "eks"}) is None
    with pytest.raises(ValueError):
        clusters.issuer_base({clusters.ISSUER_TAG: "elsewhere"})


def test_local_issuer_signs_and_verifies(tmp_path, monkeypatch):
    monkeypatch.setenv("OBLAKO_IAM_DIR", str(tmp_path))
    issuer = oidc.create("us-east-1", base="https://localhost:8024")
    assert issuer.url == f"https://localhost:8024/id/{issuer.id}"
    assert issuer.host_path == f"localhost:8024/id/{issuer.id}"
    token = oidc.service_account_token(issuer, "app", "reader")
    found, claims = oidc.verify(token)
    assert found.url == issuer.url and claims["iss"] == issuer.url
    assert oidc.by_id(issuer.id).url == issuer.url


def test_https_app_serves_discovery_and_keys(tmp_path, monkeypatch):
    monkeypatch.setenv("OBLAKO_IAM_DIR", str(tmp_path))
    issuer = oidc.create("us-east-1", base="https://localhost:8024")
    client = TestClient(create_webhook_app())
    doc = client.get(f"/id/{issuer.id}/.well-known/openid-configuration").json()
    assert doc["issuer"] == issuer.url
    assert doc["jwks_uri"] == f"{issuer.url}/keys"
    keys = client.get(f"/id/{issuer.id}/keys").json()["keys"]
    assert keys[0]["kid"] == issuer.kid()
    assert client.get(f"/id/{issuer.id}/other").status_code == 404
    assert client.get("/id/NOPE/keys").status_code == 404
