"""Session cut (users.sessions_valid_after, V091), logout revocations in Redis and Ed25519 tokens from
login-colegio-smart: the same rules as api-colegio-smart (SessionRevocation, JwtService)."""
import dataclasses
import os
import time
import uuid
from datetime import datetime, timezone

import jwt
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from sqlalchemy import update

from app import db, security
from tests.conftest import make_client, token

COURSES = "/api/lectura/courses"
REDIS_URL = os.environ.get("TEST_REDIS_URL", "redis://:testpass@localhost:6390/0")


def _ed25519():
    private = Ed25519PrivateKey.generate()
    pem = private.public_key().public_bytes(serialization.Encoding.PEM,
                                            serialization.PublicFormat.SubjectPublicKeyInfo).decode()
    return private, pem


def _signed(private, **extra):
    claims = {"iss": "colegio-smart-api", "aud": "colegio-smart-app", "sub": "user10@colegio.cl", "userId": 10,
              "institutionId": 1, "institutionRoleId": security.DOCENTE, "enabled": True,
              "permissions": {"lectura": True}, "exp": int(time.time()) + 900, "iat": int(time.time()),
              "jti": str(uuid.uuid4())}
    claims.update(extra)
    return jwt.encode(claims, private, algorithm="EdDSA")


def _settings(monkeypatch, **changes):
    monkeypatch.setattr(security, "settings", dataclasses.replace(security.settings, **changes))


def test_session_cut_in_the_db_rejects_older_tokens(engine, fake_storage):
    # PyJWT rejects an iat in the future, so the cut is in the past and the new token is issued now
    cut = int(time.time()) - 30
    with engine.begin() as c:
        c.execute(update(db.cs_users).where(db.cs_users.c.id == 10)
                  .values(sessions_valid_after=datetime.fromtimestamp(cut, timezone.utc)))
    security.stamp_cache.clear()
    assert make_client(token(iat=cut - 60)).get(COURSES).status_code == 401
    assert make_client(token(iat=cut + 30)).get(COURSES).status_code == 200


def test_login_tokens_need_its_public_key(engine, fake_storage, monkeypatch):
    login, pem = _ed25519()
    _settings(monkeypatch, jwt_public_key=pem)
    assert make_client(_signed(login)).get(COURSES).status_code == 200

    other, _ = _ed25519()
    assert make_client(_signed(other)).get(COURSES).status_code == 401

    _settings(monkeypatch, jwt_public_key="")
    assert make_client(_signed(login)).get(COURSES).status_code == 401


def test_hmac_only_while_the_migration_lasts(engine, fake_storage, monkeypatch):
    _, pem = _ed25519()
    _settings(monkeypatch, jwt_public_key=pem, jwt_accept_hmac=True)
    assert make_client(token()).get(COURSES).status_code == 200
    _settings(monkeypatch, jwt_public_key=pem, jwt_accept_hmac=False)
    assert make_client(token()).get(COURSES).status_code == 401


@pytest.fixture
def redis_client(monkeypatch):
    redis = pytest.importorskip("redis")
    client = redis.Redis.from_url(REDIS_URL, decode_responses=True, socket_connect_timeout=0.5)
    try:
        client.ping()
    except Exception as e:  # noqa: BLE001
        pytest.skip(f"no local Redis: {e}")
    prefix = f"cs:test:{uuid.uuid4()}:"
    _settings(monkeypatch, redis_url=REDIS_URL, redis_key_prefix=prefix)
    monkeypatch.setattr(security, "revocations", security._Revocations())
    yield client, prefix
    for key in client.scan_iter(f"{prefix}*"):
        client.delete(key)


def test_redis_cut_and_logout_are_seen_at_once(engine, fake_storage, redis_client):
    client, prefix = redis_client
    now = int(time.time())
    assert make_client(token(iat=now - 60, jti="a")).get(COURSES).status_code == 200

    client.set(f"{prefix}auth:revoked:a", "1", ex=60)
    assert make_client(token(iat=now - 60, jti="a")).get(COURSES).status_code == 401
    assert make_client(token(iat=now - 60, jti="b")).get(COURSES).status_code == 200

    client.set(f"{prefix}auth:valid_after:10", str((now - 30) * 1000), ex=60)
    assert make_client(token(iat=now - 60, jti="b")).get(COURSES).status_code == 401
    assert make_client(token(iat=now, jti="c")).get(COURSES).status_code == 200


def test_redis_down_falls_back_to_the_db(engine, fake_storage, monkeypatch):
    _settings(monkeypatch, redis_url="redis://localhost:1/0")
    monkeypatch.setattr(security, "revocations", security._Revocations())
    assert make_client(token()).get(COURSES).status_code == 200
