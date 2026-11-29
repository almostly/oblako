"""The dashboard refuses foreign hosts, foreign pages' changes, and files outside its build."""

import pytest
from starlette.testclient import TestClient

from oblako.dashboard import api

pytestmark = pytest.mark.skipif(not api.DIST_DIR.exists(), reason="frontend not built")


@pytest.fixture
def client() -> TestClient:
    """Return a client that addresses the dashboard as localhost."""
    return TestClient(api.app, base_url="http://localhost:8000")


def test_files_outside_the_build_are_not_served(client: TestClient) -> None:
    """An encoded ../ path gets the app page, never the file it names."""
    for depth in range(1, 8):
        resp = client.get("/" + "..%2f" * depth + "pyproject.toml")
        assert resp.status_code == 200
        assert "[project]" not in resp.text


def test_build_assets_are_served(client: TestClient) -> None:
    """A file inside the build is still served."""
    asset = next(
        p for p in api.DIST_DIR.rglob("*") if p.is_file() and p.name != "index.html"
    )
    resp = client.get("/" + asset.relative_to(api.DIST_DIR).as_posix())
    assert resp.status_code == 200
    assert resp.content == asset.read_bytes()


def test_foreign_host_is_refused(client: TestClient) -> None:
    """A rebound domain's Host header gets 400 before any code runs."""
    resp = client.post(
        "/api/notebook/run", json={"code": "print(1)"}, headers={"Host": "evil.example"}
    )
    assert resp.status_code == 400


@pytest.mark.parametrize("host", ["localhost:8000", "127.0.0.1:8000", "[::1]:8000"])
def test_local_hosts_are_answered(client: TestClient, host: str) -> None:
    """Every local name reaches the API."""
    assert client.get("/api/config", headers={"Host": host}).status_code == 200


def test_foreign_origin_cannot_change_state(client: TestClient) -> None:
    """A form posted from another site is refused; the dashboard's own page is not."""
    code = {"code": "print(1)"}
    foreign = client.post(
        "/api/notebook/run", json=code, headers={"Origin": "https://evil.example"}
    )
    assert foreign.status_code == 403
    own = client.post(
        "/api/notebook/run", json=code, headers={"Origin": "http://localhost:8000"}
    )
    assert own.status_code == 200


def test_extra_hosts_come_from_the_environment(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """OBLAKO_DASHBOARD_HOSTS adds names the dashboard answers."""
    monkeypatch.setenv("OBLAKO_DASHBOARD_HOSTS", "devbox.internal, other.lan")
    assert (
        client.get("/api/config", headers={"Host": "devbox.internal:8000"}).status_code
        == 200
    )
    assert client.get("/api/config", headers={"Host": "nope.lan"}).status_code == 400
