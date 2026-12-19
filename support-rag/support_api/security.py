"""Short-lived service credentials for the demo trust chain.

The chat API never forwards the passenger's chat key. It mints an MCP token
(audience ``rahro-mcp``), and the MCP server mints a separate backend
delegation token (audience ``rahro-backend``). Each hop has its own secret, so
a token for one service is rejected by the other. HS256 keeps the demo free of
a key server. A deployment would use asymmetric keys per issuer.
"""

import time
import uuid
from dataclasses import dataclass

import jwt

ALGORITHM = "HS256"
MCP_AUDIENCE = "rahro-mcp"
BACKEND_AUDIENCE = "rahro-backend"
MIN_SECRET = 32


class TokenError(Exception):
    pass


@dataclass(frozen=True)
class Principal:
    subject: str
    role: str
    scopes: frozenset[str]
    issuer: str
    expires_at: int

    def allows(self, scope: str) -> bool:
        return scope in self.scopes


def check_secret(secret: str, name: str) -> str:
    if len(secret) < MIN_SECRET or any(not 33 <= ord(c) <= 126 for c in secret):
        raise ValueError(f"{name} must be at least {MIN_SECRET} printable ASCII characters")
    return secret


def mint(
    secret: str,
    *,
    issuer: str,
    audience: str,
    subject: str,
    role: str,
    scopes: list[str] | tuple[str, ...],
    ttl_seconds: int = 120,
    now: float | None = None,
) -> str:
    issued = int(now if now is not None else time.time())
    claims = {
        "iss": issuer,
        "aud": audience,
        "sub": subject,
        "role": role,
        "scope": " ".join(sorted(set(scopes))),
        "iat": issued,
        "exp": issued + ttl_seconds,
        "jti": uuid.uuid4().hex,
    }
    return jwt.encode(claims, secret, algorithm=ALGORITHM)


def verify(
    token: str,
    secret: str,
    *,
    audience: str,
    issuers: dict[str, frozenset[str]],
    now: float | None = None,
) -> Principal:
    """Verify signature, audience, expiry and which roles each issuer may assert."""
    try:
        claims = jwt.decode(
            token,
            secret,
            algorithms=[ALGORITHM],
            audience=audience,
            options={"require": ["exp", "iat", "iss", "aud", "sub"], "verify_exp": now is None},
        )
    except jwt.PyJWTError as exc:
        raise TokenError("invalid_token") from exc
    if now is not None and claims["exp"] <= now:
        raise TokenError("expired_token")
    issuer, role, subject = claims.get("iss"), claims.get("role"), claims.get("sub")
    if not isinstance(issuer, str) or role not in issuers.get(issuer, frozenset()):
        raise TokenError("issuer_not_allowed")
    if not isinstance(subject, str) or not subject or len(subject) > 64:
        raise TokenError("invalid_subject")
    scope = claims.get("scope", "")
    if not isinstance(scope, str):
        raise TokenError("invalid_scope")
    return Principal(subject, role, frozenset(scope.split()), issuer, int(claims["exp"]))
