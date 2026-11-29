"""Host engines listen on this machine and its containers, never on every interface."""

import ast
import socket
from pathlib import Path

import pytest

from oblako.engines import listen

ROOT = Path(__file__).resolve().parents[2] / "oblako"


def _no_docker(monkeypatch: pytest.MonkeyPatch) -> None:
    """Make docker.from_env fail, as on a machine without a running engine."""
    import docker
    import docker.errors

    def refuse() -> None:
        raise docker.errors.DockerException("no engine")

    monkeypatch.setattr(docker, "from_env", refuse)


def test_without_docker_engines_listen_on_loopback(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """No docker engine means no containers to serve, so loopback is enough."""
    monkeypatch.delenv("OBLAKO_BIND_ADDRESS", raising=False)
    _no_docker(monkeypatch)
    assert listen.addresses() == ["127.0.0.1", "::1"]


def test_bind_address_override(monkeypatch: pytest.MonkeyPatch) -> None:
    """OBLAKO_BIND_ADDRESS opens engines to the network on purpose."""
    monkeypatch.setenv("OBLAKO_BIND_ADDRESS", "0.0.0.0")
    assert listen.addresses() == ["0.0.0.0"]


def test_sockets_bind_each_address(monkeypatch: pytest.MonkeyPatch) -> None:
    """Every address gets its own socket on the same port."""
    monkeypatch.delenv("OBLAKO_BIND_ADDRESS", raising=False)
    _no_docker(monkeypatch)
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    bound = listen.sockets(port)
    try:
        names = {s.getsockname()[0] for s in bound}
        assert "127.0.0.1" in names
        assert names <= {"127.0.0.1", "::1"}
        assert all(s.getsockname()[1] == port for s in bound)
    finally:
        for s in bound:
            s.close()


WILDCARDS = ("0.0.0.0", "::")


def _wildcard_binds(path: Path) -> list[int]:
    """Return the lines where a ``host`` argument or default is an every-interface address."""
    lines: list[int] = []
    for node in ast.walk(ast.parse(path.read_text())):
        if isinstance(node, ast.keyword) and node.arg == "host":
            if isinstance(node.value, ast.Constant) and node.value.value in WILDCARDS:
                lines.append(node.lineno)
        elif isinstance(node, ast.FunctionDef):
            args = node.args.args[len(node.args.args) - len(node.args.defaults) :]
            for arg, default in zip(args, node.args.defaults, strict=True):
                if (
                    arg.arg == "host"
                    and isinstance(default, ast.Constant)
                    and default.value in WILDCARDS
                ):
                    lines.append(default.lineno)
    return lines


def test_no_host_process_listens_on_every_interface() -> None:
    """No server oblako runs on the host is started with host 0.0.0.0 or ::."""
    found = {
        f"{path.relative_to(ROOT)}:{line}"
        for path in ROOT.rglob("*.py")
        if "images" not in path.parts  # those run inside containers
        for line in _wildcard_binds(path)
    }
    assert not found
