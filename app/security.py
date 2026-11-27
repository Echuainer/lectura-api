"""Authentication with the api-colegio-smart session (same JWT, same cookie) and role checks.

Mirrors api-colegio-smart: JwtService (Ed25519 from login-colegio-smart, or HMAC-SHA during the migration; issuer and
audience required), JwtAuthFilter (rejects tokens issued before the last password change or session cut, and tokens
revoked at logout) and RoleGuard (role per endpoint, data scoped to the token's institution).
"""
import functools
import logging
import secrets
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone

import jwt
from fastapi import Depends, HTTPException, Request
from sqlalchemy import select
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.responses import JSONResponse

from app import db
from app.logging_config import request_context
from app.settings import settings

# com.educa.api.security.InstitutionRole
DOCENTE, INSPECTOR, ENCARGADO_CONVIVENCIA, DUPLA_PSICOSOCIAL, DIRECTIVO, EQUIPO_PIE, ESTUDIANTE, APODERADO = range(1, 9)
STAFF = (DOCENTE, DIRECTIVO, EQUIPO_PIE)
NEVER_CHANGED = 0
# Module key in api-colegio-smart (permissions / plan_type_permissions), embedded in the JWT at login
PERMISSION = "lectura"

SUPER_ADMIN = "SuperAdmin"
log = logging.getLogger("lectura.auth")



@dataclass(frozen=True)
class AuthContext:
    user_id: int
    email: str
    institution_id: int
    role_id: int | None
    teacher_id: int | None = None
    platform_role: str | None = None
    permissions: dict = field(default_factory=dict)

    @property
    def is_superadmin(self) -> bool:
        """Colegio Smart team (platformRole SuperAdmin). AdminColegio, or the pre-V090 "Admin" that always comes
        with a school here, only manages its own school: no plan bypass, no internal tools."""
        return self.platform_role == SUPER_ADMIN


def _utc(value: datetime) -> datetime:
    """TIMESTAMPTZ comes back aware from Postgres; a naive value (SQLite) is UTC, never the server's local time."""
    return value if value.tzinfo else value.replace(tzinfo=timezone.utc)


class _StampCache:
    """(password_changed_at in epoch seconds, sessions_valid_after in epoch millis) per user, 60 s like
    UserSecurityStampCache. None if the user is gone; NEVER_CHANGED where the stamp was never set."""

    def __init__(self, ttl=60.0, size=10_000):
        self.ttl, self.size, self._data = ttl, size, {}

    def get(self, user_id: int) -> tuple[int, int] | None:
        hit = self._data.get(user_id)
        if hit and time.monotonic() - hit[1] < self.ttl:
            return hit[0]
        with db.engine.connect() as conn:
            row = conn.execute(select(db.cs_users.c.password_changed_at, db.cs_users.c.sessions_valid_after)
                               .where(db.cs_users.c.id == user_id)).first()
        stamps = None if row is None else (
            int(_utc(row[0]).timestamp()) if row[0] else NEVER_CHANGED,
            int(_utc(row[1]).timestamp() * 1000) if row[1] else NEVER_CHANGED)
        if len(self._data) >= self.size:
            self._data.clear()
        self._data[user_id] = (stamps, time.monotonic())
        return stamps

    def clear(self):
        self._data.clear()


stamp_cache = _StampCache()


class _Revocations:
    """Session cuts and logout revocations in the shared Redis (contract with api-colegio-smart, see
    docs/plan-login-redis.md in app-colegio-smart): {prefix}auth:valid_after:{userId} = epoch millis and
    {prefix}auth:revoked:{jti} = "1". Without REDIS_URL, or with Redis down, nothing is revoked here: the session cut
    still arrives through the DB (stamp_cache); only the single-device logout is lost meanwhile."""

    RETRY_AFTER = 30.0

    def __init__(self):
        self._client = None
        self._retry_at = 0.0
        self._warned_at = 0.0

    def _redis(self):
        if not settings.redis_url or time.monotonic() < self._retry_at:
            return None
        if self._client is None:
            import redis
            self._client = redis.Redis.from_url(settings.redis_url, socket_timeout=0.3, socket_connect_timeout=0.5,
                                                decode_responses=True)
        return self._client

    def _failed(self, e: Exception):
        self._retry_at = time.monotonic() + self.RETRY_AFTER
        if time.monotonic() - self._warned_at >= 60:
            self._warned_at = time.monotonic()
            log.warning("[REDIS] Redis no disponible, se usa el respaldo | uso=revocacion motivo=%s", e)

    def check(self, user_id: int, jti: str | None) -> tuple[int, bool]:
        """(valid_after epoch millis or 0, whether the jti is revoked)."""
        r = self._redis()
        if r is None:
            return 0, False
        prefix = settings.redis_key_prefix
        try:
            pipe = r.pipeline(transaction=False)
            pipe.get(f"{prefix}auth:valid_after:{user_id}")
            pipe.exists(f"{prefix}auth:revoked:{jti}") if jti else pipe.exists(f"{prefix}auth:revoked:-")
            valid_after, revoked = pipe.execute()
            return (int(valid_after) if valid_after else 0), bool(revoked) and jti is not None
        except Exception as e:  # noqa: BLE001 — any Redis failure falls back to the DB
            self._failed(e)
            return 0, False


revocations = _Revocations()


def _unauthorized(detail="No autorizado"):
    return HTTPException(status_code=401, detail=detail)


_HMAC = ["HS256", "HS384", "HS512"]  # jjwt's signWith(key) picks the algorithm from the key length


def _public_key():
    return _load_public_key(settings.jwt_public_key.strip())


@functools.lru_cache(maxsize=4)
def _load_public_key(value: str):
    if not value:
        return None
    if "BEGIN PUBLIC KEY" not in value:
        value = "-----BEGIN PUBLIC KEY-----\n" + value + "\n-----END PUBLIC KEY-----\n"
    from cryptography.hazmat.primitives.serialization import load_pem_public_key
    return load_pem_public_key(value.encode())


def decode_token(token: str) -> dict:
    """EdDSA: only login-colegio-smart's public key (no one else can issue). HS*: the shared secret, while the migration
    lasts. Any other algorithm is rejected."""
    try:
        alg = jwt.get_unverified_header(token).get("alg")
        if alg == "EdDSA" and _public_key() is not None:
            key, algorithms = _public_key(), ["EdDSA"]
        elif alg in _HMAC and settings.jwt_accept_hmac:
            if len(settings.jwt_secret.encode()) < 32:
                raise RuntimeError("JWT_SECRET must be at least 32 characters (same value as api-colegio-smart)")
            key, algorithms = settings.jwt_secret.encode(), _HMAC
        else:
            raise jwt.InvalidAlgorithmError(f"signature algorithm not accepted: {alg}")
        return jwt.decode(token, key, algorithms=algorithms,
                          issuer=settings.jwt_issuer, audience=settings.jwt_audience,
                          options={"require": ["exp", "iss", "aud"]})
    except jwt.PyJWTError as e:
        # like JwtAuthFilter: the reason, never the token. An expired session is normal (INFO); anything else
        # (bad signature, malformed, wrong aud/iss) is suspicious or a misconfiguration (WARNING)
        level = logging.INFO if isinstance(e, jwt.ExpiredSignatureError) else logging.WARNING
        log.log(level, "[AUTH] invalid token: %s: %s", type(e).__name__, e)
        raise _unauthorized() from e


def _is_stale(claims: dict) -> bool:
    """Like SessionRevocation.isRevoked: password changed, session cut (DB or Redis) or token revoked at logout."""
    user_id = claims.get("userId")
    if user_id is None:
        return False
    stamps = stamp_cache.get(int(user_id))
    if stamps is None:
        return True  # user deleted
    password_stamp, db_valid_after = stamps
    if password_stamp != NEVER_CHANGED:
        token_stamp = claims.get("passwordChangedAt")
        if token_stamp is None or int(token_stamp) < password_stamp:
            return True
    issued_ms = int(claims.get("iat") or 0) * 1000
    if issued_ms < db_valid_after:
        return True
    redis_valid_after, revoked = revocations.check(int(user_id), claims.get("jti"))
    return issued_ms < redis_valid_after or revoked


def current_user(request: Request) -> AuthContext:
    token = request.cookies.get(settings.auth_cookie_name)
    if not token:
        header = request.headers.get("Authorization", "")
        token = header[7:] if header.startswith("Bearer ") else None
    if not token:
        log.info("[AUTH] no auth cookie | %s %s | cookies=%s", request.method, request.url.path,
                    sorted(request.cookies), extra={"reason": "no_cookie"})
        raise _unauthorized()
    claims = decode_token(token)
    if claims.get("mustChangePassword") or claims.get("enabled") is False or _is_stale(claims):
        log.warning("[AUTH] rejected | userId=%s mustChangePassword=%s enabled=%s stale=%s", claims.get("userId"),
                    claims.get("mustChangePassword"), claims.get("enabled"), _is_stale(claims))
        raise _unauthorized()
    if claims.get("institutionId") is None or claims.get("userId") is None:
        raise HTTPException(status_code=403, detail="El usuario no pertenece a una institución")
    ctx = request_context.get()
    if ctx is not None:  # the access log and every log line of this request carry who made it
        ctx.update(userId=int(claims["userId"]), institutionId=int(claims["institutionId"]))
    return AuthContext(
        user_id=int(claims["userId"]), email=claims.get("sub", ""), institution_id=int(claims["institutionId"]),
        role_id=claims.get("institutionRoleId"), teacher_id=claims.get("teacherId"),
        platform_role=claims.get("platformRole"), permissions=claims.get("permissions") or {})


def require_role(*roles: int):
    """Dependency: the user's plan includes the module (permission `lectura`, SuperAdmin bypasses it, as in the
    platform) and they have one of the institution roles (RoleGuard.requireRole)."""

    def dependency(ctx: AuthContext = Depends(current_user)) -> AuthContext:
        if not ctx.is_superadmin and ctx.permissions.get(PERMISSION) is not True:
            raise HTTPException(status_code=403, detail="Su plan no incluye Fluidez Lectora")
        if ctx.role_id not in roles:
            raise HTTPException(status_code=403, detail="No tiene permiso para esta acción")
        return ctx

    return dependency


staff = require_role(*STAFF)
directors = require_role(DIRECTIVO)


def admins(ctx: AuthContext = Depends(current_user)) -> AuthContext:
    """Dependency: SuperAdmin only (internal tools such as the prosody validation study)."""
    if not ctx.is_superadmin:
        raise HTTPException(status_code=403, detail="No tiene permiso para esta acción")
    return ctx


class CsrfMiddleware(BaseHTTPMiddleware):
    """Double-submit cookie, like CookieCsrfTokenRepository in api-colegio-smart: every write must echo the
    XSRF-TOKEN cookie in the X-XSRF-TOKEN header. The cookie is written on safe responses when missing."""

    SAFE = {"GET", "HEAD", "OPTIONS"}

    async def dispatch(self, request, call_next):
        cookie = request.cookies.get("XSRF-TOKEN")
        if request.method not in self.SAFE:
            header = request.headers.get("X-XSRF-TOKEN")
            if not cookie or not header or not secrets.compare_digest(cookie, header):
                return JSONResponse({"detail": "Token CSRF inválido"}, status_code=403)
        response = await call_next(request)
        if request.method in self.SAFE and not cookie:
            response.set_cookie("XSRF-TOKEN", secrets.token_urlsafe(32), path="/", samesite="lax",
                                secure=settings.csrf_cookie_secure, httponly=False)
        return response
