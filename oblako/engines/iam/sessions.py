"""Temporary credentials oblako's STS issues, and the identities they belong to.

``AssumeRoleWithWebIdentity`` and ``AssumeRole`` through the IAM gateway mint
credentials here: an ``ASIA...`` access key, its secret and a session token,
each tied to the role session that holds it. The gateway looks a request's key
up here to check its signature and to find the role whose policies decide it.

Sessions are kept in ``~/.oblako/iam/sessions.json`` (readable by you only), so
they outlive a restart of the gateway, and are dropped once expired.
"""

from __future__ import annotations

import json
import secrets
import string
import threading
import time
from dataclasses import asdict, dataclass, field

from .oidc import state_dir

_ALPHABET = string.ascii_uppercase + string.digits
_lock = threading.Lock()


def _random(prefix: str, length: int) -> str:
    """Return ``prefix`` plus random upper-case letters and digits, ``length`` in all."""
    return prefix + "".join(
        secrets.choice(_ALPHABET) for _ in range(length - len(prefix))
    )


@dataclass
class Session:
    """One role session and its temporary credentials."""

    access_key_id: str
    secret_access_key: str
    session_token: str
    role_arn: str
    role_id: str
    session_name: str
    expiration: float
    source: str  # "web-identity" or "assume-role"
    # who assumed the role: the token's sub, or the caller's ARN
    source_identity: str = ""
    provider_arn: str = ""
    audience: str = ""
    created: float = field(default_factory=time.time)

    @property
    def account(self) -> str:
        """Return the role's account."""
        return self.role_arn.split(":")[4]

    @property
    def role_name(self) -> str:
        """Return the role's name (without its path)."""
        return self.role_arn.rsplit("/", 1)[-1]

    @property
    def arn(self) -> str:
        """Return the session's ARN: ``arn:aws:sts::ACCOUNT:assumed-role/ROLE/SESSION``."""
        return f"arn:aws:sts::{self.account}:assumed-role/{self.role_name}/{self.session_name}"

    @property
    def user_id(self) -> str:
        """Return the caller's user id, ``ROLEID:SESSION``, as GetCallerIdentity gives it."""
        return f"{self.role_id}:{self.session_name}"

    def expired(self, now: float | None = None) -> bool:
        """Return True once the credentials have expired."""
        return (now or time.time()) >= self.expiration


def _path():
    """Return the sessions file."""
    return state_dir() / "sessions.json"


def _load() -> dict[str, Session]:
    """Read the unexpired sessions, by access key id."""
    path = _path()
    if not path.exists():
        return {}
    try:
        raw = json.loads(path.read_text())
    except ValueError:
        return {}
    now = time.time()
    sessions = {}
    for key, value in raw.items():
        try:
            session = Session(**value)
        except TypeError:
            continue
        if not session.expired(now):
            sessions[key] = session
    return sessions


def _save(sessions: dict[str, Session]) -> None:
    """Write the sessions file, readable by its owner only."""
    path = _path()
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps({k: asdict(v) for k, v in sessions.items()}))
    tmp.chmod(0o600)
    tmp.replace(path)


def mint(
    *,
    role_arn: str,
    role_id: str,
    session_name: str,
    duration: int,
    source: str,
    source_identity: str = "",
    provider_arn: str = "",
    audience: str = "",
) -> Session:
    """Issue new temporary credentials for a role session and record them."""
    session = Session(
        access_key_id=_random("ASIA", 20),
        secret_access_key=secrets.token_urlsafe(30)[:40],
        session_token="IQoJb3JpZ2luX2VjE" + secrets.token_urlsafe(180),
        role_arn=role_arn,
        role_id=role_id,
        session_name=session_name,
        expiration=time.time() + duration,
        source=source,
        source_identity=source_identity,
        provider_arn=provider_arn,
        audience=audience,
    )
    with _lock:
        sessions = _load()
        sessions[session.access_key_id] = session
        _save(sessions)
    return session


def lookup(access_key_id: str) -> Session | None:
    """Return the live session for an access key, or None (unknown or expired)."""
    with _lock:
        return _load().get(access_key_id)


def revoke_role(role_arn: str) -> int:
    """Drop every session of a role (as deleting the role would); return how many."""
    with _lock:
        sessions = _load()
        kept = {k: v for k, v in sessions.items() if v.role_arn != role_arn}
        _save(kept)
    return len(sessions) - len(kept)


def all_sessions() -> list[Session]:
    """Return the live sessions, newest first."""
    with _lock:
        return sorted(_load().values(), key=lambda s: s.created, reverse=True)
