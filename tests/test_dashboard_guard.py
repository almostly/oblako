"""The dashboard refuses foreign hosts, other sites' requests, and files outside its build."""

import pytest
from starlette.testclient import TestClient

from oblako.dashboard import api

needs_build = pytest.mark.skipif(not api.DIST_DIR.exists(), reason="frontend not built")
CODE = {"code": "print(1)"}


@pytest.fixture
def client() -> TestClient:
    """Return a client that addresses the dashboard as localhost."""
    return TestClient(api.app, base_url="http://localhost:8000")


@needs_build
def test_files_outside_the_build_are_not_served(client: TestClient) -> None:
    """An encoded ../ path gets the app page, never the file it names."""
    for depth in range(1, 8):
        resp = client.get("/" + "..%2f" * depth + "pyproject.toml")
        assert resp.status_code == 200
        assert "[project]" not in resp.text


@needs_build
def test_build_files_are_served(client: TestClient) -> None:
    """A file at the build's top level, outside /assets, is still served."""
    resp = client.get("/favicon.svg")
    assert resp.status_code == 200
    assert resp.content == (api.DIST_DIR / "favicon.svg").read_bytes()


def test_foreign_host_is_refused(client: TestClient) -> None:
    """A rebound domain's Host header gets 400 before any code runs."""
    resp = client.post("/api/notebook/run", json=CODE, headers={"Host": "evil.example"})
    assert resp.status_code == 400


def test_malformed_host_is_refused(client: TestClient) -> None:
    """A Host that does not parse gets 400, not a server error."""
    assert client.get("/api/config", headers={"Host": "[::1"}).status_code == 400


@pytest.mark.parametrize("host", ["localhost:8000", "127.0.0.1:8000", "[::1]:8000"])
def test_local_hosts_are_answered(client: TestClient, host: str) -> None:
    """Every local name reaches the API."""
    assert client.get("/api/config", headers={"Host": host}).status_code == 200


@pytest.mark.parametrize(
    "origin", ["https://evil.example", "http://localhost:9999", "null", "http://[::1"]
)
def test_other_pages_cannot_change_state(client: TestClient, origin: str) -> None:
    """A post from another site, another local port, or an opaque origin is refused."""
    resp = client.post("/api/notebook/run", json=CODE, headers={"Origin": origin})
    assert resp.status_code == 403


@pytest.mark.parametrize("origin", ["http://localhost:8000", "http://localhost:5173"])
def test_own_page_and_dev_server_can_change_state(
    client: TestClient, origin: str
) -> None:
    """The dashboard's own page and the Vite dev server reach state-changing routes."""
    resp = client.post("/api/notebook/run", json=CODE, headers={"Origin": origin})
    assert resp.status_code == 200


def test_cross_site_requests_are_refused(client: TestClient) -> None:
    """A fetch from another site is refused, even a GET; following a link is not."""
    fetch = {"Sec-Fetch-Site": "cross-site", "Sec-Fetch-Mode": "no-cors"}
    assert client.get("/api/mlflow/status", headers=fetch).status_code == 403
    link = {"Sec-Fetch-Site": "cross-site", "Sec-Fetch-Mode": "navigate"}
    assert client.get("/api/config", headers=link).status_code == 200


def test_extra_hosts_come_from_the_environment(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """OBLAKO_DASHBOARD_HOSTS adds names the dashboard answers."""
    monkeypatch.setenv("OBLAKO_DASHBOARD_HOSTS", "devbox.internal, other.lan")
    devbox = {"Host": "devbox.internal:8000"}
    assert client.get("/api/config", headers=devbox).status_code == 200
    assert client.get("/api/config", headers={"Host": "nope.lan"}).status_code == 400
