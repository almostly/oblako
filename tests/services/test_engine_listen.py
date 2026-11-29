"""Host engines listen on this machine and its containers, never on every interface."""

import ast
import socket
from pathlib import Path

import pytest

from oblako.engines import listen

ROOT = Path(__file__).resolve().parents[2] / "oblako"


def _no_docker(monkeypatch: pytest.MonkeyPatch) -> None:
    """Make the engine client fail, as on a machine without a running engine."""
    from oblako.services import backends

    def refuse(timeout: int | None = None) -> None:
        raise RuntimeError("no engine")

    monkeypatch.delenv("OBLAKO_BIND_ADDRESS", raising=False)
    monkeypatch.delenv("OBLAKO_CONTAINER_BACKEND", raising=False)
    monkeypatch.setattr(backends, "docker_client", refuse)


def _free_port() -> int:
    """Return a port nothing listens on."""
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


def test_without_docker_engines_listen_on_loopback(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """No engine means no containers to serve, so loopback is enough."""
    _no_docker(monkeypatch)
    assert listen.addresses() == (["127.0.0.1", "::1"], {"::1"})


def test_apple_container_adds_its_vmnet_gateway(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Apple's containers reach the host on the vmnet gateway, which may not be up yet."""
    _no_docker(monkeypatch)
    monkeypatch.setenv("OBLAKO_CONTAINER_BACKEND", "apple")
    wanted, optional = listen.addresses()
    assert wanted == ["127.0.0.1", "192.168.64.1", "::1"]
    assert optional == {"192.168.64.1", "::1"}


def test_bind_address_override_keeps_loopback(monkeypatch: pytest.MonkeyPatch) -> None:
    """An override adds loopback, since oblako calls its engines on localhost."""
    _no_docker(monkeypatch)
    monkeypatch.setenv("OBLAKO_BIND_ADDRESS", "10.0.0.5")
    assert listen.addresses() == (["127.0.0.1", "10.0.0.5", "::1"], {"::1"})


def test_wildcard_override_is_used_alone(monkeypatch: pytest.MonkeyPatch) -> None:
    """0.0.0.0 already covers loopback, and binding both would clash."""
    _no_docker(monkeypatch)
    monkeypatch.setenv("OBLAKO_BIND_ADDRESS", "0.0.0.0")
    assert listen.addresses() == (["0.0.0.0"], set())


def test_empty_override_is_an_error(monkeypatch: pytest.MonkeyPatch) -> None:
    """An override that names no address fails at once, not with a startup timeout."""
    _no_docker(monkeypatch)
    monkeypatch.setenv("OBLAKO_BIND_ADDRESS", " , ")
    with pytest.raises(ValueError, match="names no address"):
        listen.addresses()


def test_sockets_listen_on_each_address(monkeypatch: pytest.MonkeyPatch) -> None:
    """Every address gets its own listening socket on the same port."""
    _no_docker(monkeypatch)
    port = _free_port()
    bound = listen.sockets(port)
    try:
        names = {s.getsockname()[0] for s in bound}
        assert "127.0.0.1" in names
        assert names <= {"127.0.0.1", "::1"}
        assert all(s.getsockname()[1] == port for s in bound)
        with socket.create_connection(("127.0.0.1", port), timeout=1):
            pass  # accepted by the backlog: the socket is listening
    finally:
        for s in bound:
            s.close()


def test_unbindable_optional_address_is_skipped(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A gateway that isn't up doesn't stop the engine from serving loopback."""
    _no_docker(monkeypatch)
    monkeypatch.setattr(
        listen, "addresses", lambda: (["127.0.0.1", "192.0.2.1"], {"192.0.2.1"})
    )
    bound = listen.sockets(_free_port())
    try:
        assert [s.getsockname()[0] for s in bound] == ["127.0.0.1"]
    finally:
        for s in bound:
            s.close()


def test_unbindable_required_address_fails(monkeypatch: pytest.MonkeyPatch) -> None:
    """An address the user asked for that can't be bound is an error."""
    _no_docker(monkeypatch)
    monkeypatch.setattr(
        listen, "addresses", lambda: (["127.0.0.1", "192.0.2.1"], set())
    )
    with pytest.raises(OSError):
        listen.sockets(_free_port())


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
