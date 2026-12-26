import asyncio
import base64
from datetime import datetime, timedelta, timezone
import io
import json
import logging
import os
from pathlib import Path
import sys
import unittest
from unittest.mock import patch
from uuid import uuid4

import asyncpg
from fastapi.testclient import TestClient
import jwt
from sqlalchemy import delete, func, select, text
from sqlalchemy.exc import IntegrityError, InterfaceError as SQLInterfaceError, OperationalError, TimeoutError as SQLTimeoutError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

BACKEND_DIR = Path(__file__).resolve().parents[1]
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

import app.db.session as db_session  # noqa: E402
from app.core.config import Settings, get_settings  # noqa: E402
from app.core.errors import AppError  # noqa: E402
from app.core.logging import (  # noqa: E402
    StructuredJsonFormatter,
    configure_logging,
    redact_sensitive_text,
    register_logging_handler,
)
from app.core.rate_limit import SlidingWindowRateLimiter, auth_rate_limiter  # noqa: E402
from app.core.security import (  # noqa: E402
    create_access_token,
    decode_access_token,
    verify_password,
)
from app.db.errors import is_db_connectivity_error  # noqa: E402
from app.db.session import get_db  # noqa: E402
from app.main import create_app  # noqa: E402
from app.models import (  # noqa: E402
    Allergen,
    DietEnum,
    User,
    UserAllergen,
    UserProfile,
)
from app.schemas.auth import RegisterRequest  # noqa: E402
from app.services.auth_service import (  # noqa: E402
    authenticate_user,
    register_user,
    verify_dummy_password_async,
)
from app.services.seed_service import ALLERGEN_LABELS  # noqa: E402
from tests.test_db_schema import APPROVED_TEST_DB, validate_test_database_url  # noqa: E402

SYNTHETIC_JWT_SECRET = "synthetic-test-jwt-secret-key-at-least-32-bytes-long!"
SYNTHETIC_JWT_ISSUER = "twiggy-genie"
SYNTHETIC_JWT_AUDIENCE = "twiggy-genie-api"
SYNTHETIC_JWT_ALGORITHM = "HS256"
SYNTHETIC_JWT_TTL_SECONDS = "3600"

_ISOLATED_ENV_KEYS = (
    "DATABASE_URL",
    "JWT_SECRET",
    "JWT_ISSUER",
    "JWT_AUDIENCE",
    "JWT_ALGORITHM",
    "JWT_TTL_SECONDS",
)


class TestAuthenticationAndJwt(unittest.TestCase):
    """M2.2 registration, login, Argon2id, PyJWT, and rate-limiting tests."""

    @classmethod
    def setUpClass(cls) -> None:
        cls._prev_env = {key: os.environ.get(key) for key in _ISOLATED_ENV_KEYS}
        try:
            cls.test_url = validate_test_database_url(os.getenv("TEST_DATABASE_URL"))
            os.environ["DATABASE_URL"] = cls.test_url
            os.environ["JWT_SECRET"] = SYNTHETIC_JWT_SECRET
            os.environ["JWT_ISSUER"] = SYNTHETIC_JWT_ISSUER
            os.environ["JWT_AUDIENCE"] = SYNTHETIC_JWT_AUDIENCE
            os.environ["JWT_ALGORITHM"] = SYNTHETIC_JWT_ALGORITHM
            os.environ["JWT_TTL_SECONDS"] = SYNTHETIC_JWT_TTL_SECONDS
            get_settings.cache_clear()
            asyncio.run(db_session.reset_db_state_async())
        except Exception:
            cls._restore_env()
            raise

    @classmethod
    def _restore_env(cls) -> None:
        prev_env = getattr(cls, "_prev_env", {})
        for key in _ISOLATED_ENV_KEYS:
            prev_val = prev_env.get(key)
            if prev_val is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = prev_val
        get_settings.cache_clear()
        asyncio.run(db_session.reset_db_state_async())

    @classmethod
    def tearDownClass(cls) -> None:
        cls._restore_env()

    def setUp(self) -> None:
        auth_rate_limiter.clear()
        asyncio.run(self._prepare_test_db())
        asyncio.run(db_session.reset_db_state_async())
        self.app = create_app()

    def tearDown(self) -> None:
        auth_rate_limiter.clear()
        self.app.dependency_overrides.clear()
        asyncio.run(self._clean_users())
        asyncio.run(db_session.reset_db_state_async())

    async def _prepare_test_db(self) -> None:
        eng = create_async_engine(self.test_url)
        try:
            async with eng.begin() as conn:
                db_name = (
                    await conn.execute(text("SELECT current_database()"))
                ).scalar_one()
                if db_name != APPROVED_TEST_DB:
                    raise RuntimeError(f"Unsafe DB: {db_name}")
                await conn.execute(delete(UserAllergen))
                await conn.execute(delete(UserProfile))
                await conn.execute(delete(User))
                for code, label in ALLERGEN_LABELS.items():
                    await conn.execute(
                        text(
                            "INSERT INTO allergens (code, label) VALUES (:c, :l) "
                            "ON CONFLICT (code) DO NOTHING"
                        ),
                        {"c": code, "l": label},
                    )
        finally:
            await eng.dispose()

    async def _clean_users(self) -> None:
        eng = create_async_engine(self.test_url)
        try:
            async with eng.begin() as conn:
                db_name = (
                    await conn.execute(text("SELECT current_database()"))
                ).scalar_one()
                if db_name != APPROVED_TEST_DB:
                    raise RuntimeError(f"Unsafe cleanup DB: {db_name}")
                await conn.execute(delete(UserAllergen))
                await conn.execute(delete(UserProfile))
                await conn.execute(delete(User))
        finally:
            await eng.dispose()

    def _register_payload(self, username: str = "eval_user_1") -> dict:
        return {
            "username": username,
            "password": "s3cret_password!",
            "diet": "veg",
            "allergens": ["peanut"],
            "city": "Bengaluru",
            "budget": 300,
            "address_line": None,
            "lat": None,
            "lng": None,
        }

    def test_01_registration_success_argon2_and_db_state(self) -> None:
        raw_jwt_msg = f"Failure with raw jwt eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9.eyJzdWIiOiIxMjMifQ.sig_val"
        self.assertNotIn("eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9", redact_sensitive_text(raw_jwt_msg))

        # Verify DB error classification in auth_service (connectivity -> 503, conflict -> 500)
        async def _op_conn_err():
            raise OperationalError("SELECT 1", {}, ConnectionRefusedError("down"))

        async def _op_tx_err():
            raise OperationalError("SELECT 1", {}, RuntimeError("deadlock"))

        class _MockSess:
            def __init__(self, fn):
                self._fn = fn

            async def execute(self, *_a, **_kw):
                await self._fn()

        async def _check_db_errs() -> None:
            with self.assertRaises(AppError) as c503:
                await authenticate_user(
                    _MockSess(_op_conn_err),  # type: ignore[arg-type]
                    type("Req", (), {"username": "x", "password": "y"})(),
                )
            self.assertEqual(c503.exception.status_code, 503)

            with self.assertRaises(OperationalError):
                await authenticate_user(
                    _MockSess(_op_tx_err),  # type: ignore[arg-type]
                    type("Req", (), {"username": "x", "password": "y"})(),
                )

        asyncio.run(_check_db_errs())

        with TestClient(self.app) as client:
            resp = client.post(
                "/api/auth/register", json=self._register_payload("Eval_User_1")
            )
            self.assertEqual(resp.status_code, 201)
            body = resp.json()
            self.assertEqual(set(body.keys()), {"user"})
            user = body["user"]
            self.assertEqual(user["username"], "eval_user_1")
            self.assertEqual(
                user["profile"],
                {
                    "diet": "veg",
                    "allergens": ["peanut"],
                    "city": "Bengaluru",
                    "budget": 300,
                    "lat": None,
                    "lng": None,
                },
            )
            self.assertNotIn("password", resp.text)
            self.assertNotIn("argon2", resp.text)

        async def _verify_db() -> None:
            eng = create_async_engine(self.test_url)
            sf = async_sessionmaker(eng, class_=AsyncSession, expire_on_commit=False)
            try:
                async with sf() as s:
                    row = (
                        await s.execute(
                            select(User).where(User.username == "eval_user_1")
                        )
                    ).scalar_one()
                    self.assertEqual(row.role, "user")
                    self.assertTrue(row.password_hash.startswith("$argon2id$"))
                    self.assertTrue(
                        verify_password("s3cret_password!", row.password_hash)
                    )
                    prof = await s.get(UserProfile, row.id)
                    self.assertIsNotNone(prof)
                    self.assertEqual(prof.diet, DietEnum.VEG)  # type: ignore[union-attr]
                    self.assertEqual(prof.budget_max, 300)  # type: ignore[union-attr]
                    uas = (
                        await s.execute(
                            select(UserAllergen.allergen_code).where(
                                UserAllergen.user_id == row.id
                            )
                        )
                    ).scalars().all()
                    self.assertEqual(uas, ["peanut"])
            finally:
                await eng.dispose()

        asyncio.run(_verify_db())

    def test_02_registration_validation_duplicates_and_rollback(self) -> None:
        raw_jwt_msg = f"Failure with raw jwt eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9.eyJzdWIiOiIxMjMifQ.sig_val"
        self.assertNotIn("eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9", redact_sensitive_text(raw_jwt_msg))

        # Verify DB error classification in auth_service (connectivity -> 503, conflict -> 500)
        async def _op_conn_err():
            raise OperationalError("SELECT 1", {}, ConnectionRefusedError("down"))

        async def _op_tx_err():
            raise OperationalError("SELECT 1", {}, RuntimeError("deadlock"))

        class _MockSess:
            def __init__(self, fn):
                self._fn = fn

            async def execute(self, *_a, **_kw):
                await self._fn()

        async def _check_db_errs() -> None:
            with self.assertRaises(AppError) as c503:
                await authenticate_user(
                    _MockSess(_op_conn_err),  # type: ignore[arg-type]
                    type("Req", (), {"username": "x", "password": "y"})(),
                )
            self.assertEqual(c503.exception.status_code, 503)

            with self.assertRaises(OperationalError):
                await authenticate_user(
                    _MockSess(_op_tx_err),  # type: ignore[arg-type]
                    type("Req", (), {"username": "x", "password": "y"})(),
                )

        asyncio.run(_check_db_errs())

        with TestClient(self.app) as client:
            r1 = client.post(
                "/api/auth/register", json=self._register_payload("alice_one")
            )
            self.assertEqual(r1.status_code, 201)

            # Case-insensitive duplicate -> 409 CONFLICT
            r_dup = client.post(
                "/api/auth/register", json=self._register_payload("ALICE_ONE")
            )
            self.assertEqual(r_dup.status_code, 409)
            self.assertEqual(r_dup.json()["error"]["code"], "CONFLICT")

            # Validation rejections -> 422 VALIDATION
            bad_payloads = [
                {**self._register_payload("u1"), "username": "x"},  # too short
                {**self._register_payload("u2"), "password": "short"},  # < 8
                {**self._register_payload("u3"), "city": "Kolkata"},  # invalid city
                {**self._register_payload("u4"), "diet": "keto"},  # invalid diet
                {**self._register_payload("u5"), "allergens": ["sesame"]},  # invalid allergen
                {**self._register_payload("u6"), "role": "admin"},  # extra forbidden field
                {**self._register_payload("u7"), "lat": 12.9, "lng": None},  # unpaired coord
                {**self._register_payload("u8"), "address_line": "bad\x00addr"},  # embedded NUL
            ]
            for bad in bad_payloads:
                resp = client.post("/api/auth/register", json=bad)
                self.assertEqual(resp.status_code, 422, f"Expected 422 for {bad}")
                self.assertEqual(resp.json()["error"]["code"], "VALIDATION")

        # Missing JWT_SECRET must fail BEFORE committing any user
        with patch.dict(os.environ, {"JWT_SECRET": ""}):
            asyncio.run(db_session.reset_db_state_async())
            app_no_jwt = create_app()
            with TestClient(app_no_jwt, raise_server_exceptions=False) as c_no:
                r_fail = c_no.post(
                    "/api/auth/register", json=self._register_payload("no_jwt_user")
                )
                self.assertEqual(r_fail.status_code, 500)
        asyncio.run(db_session.reset_db_state_async())

        # Missing allergen row in DB rolls back user atomically
        async def _check_rollback_and_concurrency() -> None:
            eng = create_async_engine(self.test_url)
            sf = async_sessionmaker(eng, class_=AsyncSession, expire_on_commit=False)
            try:
                async with sf() as s:
                    # Only alice_one exists; no_jwt_user was never committed
                    names = (await s.execute(select(User.username))).scalars().all()
                    self.assertEqual(names, ["alice_one"])

                # Concurrent duplicate registration -> exactly 1 succeeds, 1 gets 409
                async def _reg(uname: str) -> str:
                    async with sf() as s:
                        try:
                            await register_user(
                                s, RegisterRequest(**self._register_payload(uname))
                            )
                            return "ok"
                        except AppError as exc:
                            return f"err:{exc.status_code}"

                outcomes = await asyncio.gather(
                    _reg("concurrent_u"), _reg("CONCURRENT_U")
                )
                self.assertEqual(sorted(outcomes), ["err:409", "ok"])
            finally:
                await eng.dispose()

        asyncio.run(_check_rollback_and_concurrency())

    def test_02b_mid_transaction_registration_rollback(self) -> None:
        async def _run() -> None:
            eng = create_async_engine(self.test_url)
            sf = async_sessionmaker(eng, class_=AsyncSession, expire_on_commit=False)
            try:
                # Seed unrelated baseline user
                async with sf() as s:
                    async with s.begin():
                        base_u = User(username="baseline_user", password_hash="x")
                        s.add(base_u)
                        await s.flush()
                        s.add(
                            UserProfile(
                                user_id=base_u.id, diet=DietEnum.VEG, city="Pune"
                            )
                        )
                        s.add(UserAllergen(user_id=base_u.id, allergen_code="soy"))

                # Simulate failure AFTER User insert has flushed and UserProfile has been added (before second flush)
                orig_ua_cls = UserAllergen

                def _fail_on_allergen(*_args, **_kwargs):
                    raise RuntimeError("Simulated mid-tx allergen failure")

                async with sf() as s:
                    with self.assertRaises(RuntimeError):
                        with patch(
                            "app.services.auth_service.UserAllergen",
                            side_effect=_fail_on_allergen,
                        ):
                            await register_user(
                                s,
                                RegisterRequest(**self._register_payload("rolled_back_u")),
                            )

                # Fresh independent session verifies full rollback + baseline preserved
                async with sf() as s_fresh:
                    attempted = (
                        await s_fresh.execute(
                            select(User).where(User.username == "rolled_back_u")
                        )
                    ).scalar_one_or_none()
                    self.assertIsNone(attempted)
                    self.assertEqual(
                        (
                            await s_fresh.execute(
                                select(func.count()).select_from(UserProfile)
                            )
                        ).scalar_one(),
                        1,
                    )
                    self.assertEqual(
                        (
                            await s_fresh.execute(
                                select(func.count()).select_from(UserAllergen)
                            )
                        ).scalar_one(),
                        1,
                    )
                    base_check = (
                        await s_fresh.execute(
                            select(User).where(User.username == "baseline_user")
                        )
                    ).scalar_one_or_none()
                    self.assertIsNotNone(base_check)
                    _ = orig_ua_cls
            finally:
                await eng.dispose()

        asyncio.run(_run())

    def test_03_login_success_and_generic_failures(self) -> None:
        raw_jwt_msg = f"Failure with raw jwt eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9.eyJzdWIiOiIxMjMifQ.sig_val"
        self.assertNotIn("eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9", redact_sensitive_text(raw_jwt_msg))

        # Verify DB error classification in auth_service (connectivity -> 503, conflict -> 500)
        async def _op_conn_err():
            raise OperationalError("SELECT 1", {}, ConnectionRefusedError("down"))

        async def _op_tx_err():
            raise OperationalError("SELECT 1", {}, RuntimeError("deadlock"))

        class _MockSess:
            def __init__(self, fn):
                self._fn = fn

            async def execute(self, *_a, **_kw):
                await self._fn()

        async def _check_db_errs() -> None:
            with self.assertRaises(AppError) as c503:
                await authenticate_user(
                    _MockSess(_op_conn_err),  # type: ignore[arg-type]
                    type("Req", (), {"username": "x", "password": "y"})(),
                )
            self.assertEqual(c503.exception.status_code, 503)

            with self.assertRaises(OperationalError):
                await authenticate_user(
                    _MockSess(_op_tx_err),  # type: ignore[arg-type]
                    type("Req", (), {"username": "x", "password": "y"})(),
                )

        asyncio.run(_check_db_errs())

        with TestClient(self.app) as client:
            client.post("/api/auth/register", json=self._register_payload("login_user"))

            # Case-normalized login succeeds
            ok = client.post(
                "/api/auth/login",
                json={"username": "  LOGIN_USER ", "password": "s3cret_password!"},
            )
            self.assertEqual(ok.status_code, 200)
            body = ok.json()
            self.assertEqual(body["token_type"], "bearer")
            self.assertEqual(body["expires_in"], 3600)
            uid = decode_access_token(body["token"])
            self.assertIsNotNone(uid)

            # Wrong password, malformed stored hash, and unknown username return identical 401
            bad_pw = client.post(
                "/api/auth/login",
                json={"username": "login_user", "password": "wrong_password!"},
            )
            with patch(
                "app.services.auth_service.verify_dummy_password_async",
                wraps=verify_dummy_password_async,
            ) as mock_dummy:
                bad_user = client.post(
                    "/api/auth/login",
                    json={"username": "nonexistent_user", "password": "s3cret_password!"},
                )
                mock_dummy.assert_awaited_once()
            self.assertEqual(bad_pw.status_code, 401)
            self.assertEqual(bad_user.status_code, 401)
            self.assertEqual(bad_pw.json(), bad_user.json())
            self.assertEqual(bad_pw.headers.get("www-authenticate"), "Bearer")

        # Malformed stored password hash fails safely with 401
        async def _test_malformed_hash() -> None:
            eng = create_async_engine(self.test_url)
            sf = async_sessionmaker(eng, class_=AsyncSession, expire_on_commit=False)
            try:
                async with sf() as s:
                    async with s.begin():
                        s.add(
                            User(
                                username="corrupt_hash_u",
                                password_hash="$argon2id$corrupted_hash",
                            )
                        )
                with TestClient(self.app) as c:
                    r_corrupt = c.post(
                        "/api/auth/login",
                        json={
                            "username": "corrupt_hash_u",
                            "password": "s3cret_password!",
                        },
                    )
                    self.assertEqual(r_corrupt.status_code, 401)
            finally:
                await eng.dispose()

        asyncio.run(_test_malformed_hash())

    def test_04_jwt_claims_validation_and_rejection(self) -> None:
        uid = uuid4()
        token, ttl = create_access_token(uid)
        self.assertEqual(ttl, 3600)
        self.assertEqual(decode_access_token(token), uid)

        decoded = jwt.decode(
            token,
            SYNTHETIC_JWT_SECRET,
            algorithms=["HS256"],
            audience="twiggy-genie-api",
        )
        self.assertEqual(decoded["sub"], str(uid))
        self.assertEqual(decoded["iss"], "twiggy-genie")
        self.assertEqual(decoded["aud"], "twiggy-genie-api")

        now = datetime.now(timezone.utc)
        bad_tokens = [
            "not.a.jwt",
            jwt.encode(
                {
                    "sub": str(uid),
                    "iss": "twiggy-genie",
                    "aud": "twiggy-genie-api",
                    "exp": int((now - timedelta(seconds=10)).timestamp()),
                },
                SYNTHETIC_JWT_SECRET,
                algorithm="HS256",
            ),
            jwt.encode(
                {
                    "sub": str(uid),
                    "iss": "twiggy-genie",
                    "aud": "twiggy-genie-api",
                    "exp": int((now + timedelta(minutes=5)).timestamp()),
                },
                "wrong-secret-key-with-at-least-32-characters",
                algorithm="HS256",
            ),
            jwt.encode(
                {
                    "sub": str(uid),
                    "iss": "wrong-issuer",
                    "aud": "twiggy-genie-api",
                    "exp": int((now + timedelta(minutes=5)).timestamp()),
                },
                SYNTHETIC_JWT_SECRET,
                algorithm="HS256",
            ),
            jwt.encode(
                {
                    "sub": str(uid),
                    "iss": "twiggy-genie",
                    "aud": "wrong-audience",
                    "exp": int((now + timedelta(minutes=5)).timestamp()),
                },
                SYNTHETIC_JWT_SECRET,
                algorithm="HS256",
            ),
            jwt.encode(
                {
                    "sub": "not-a-uuid",
                    "iss": "twiggy-genie",
                    "aud": "twiggy-genie-api",
                    "exp": int((now + timedelta(minutes=5)).timestamp()),
                },
                SYNTHETIC_JWT_SECRET,
                algorithm="HS256",
            ),
            jwt.encode(
                {
                    "iss": "twiggy-genie",
                    "aud": "twiggy-genie-api",
                    "exp": int((now + timedelta(minutes=5)).timestamp()),
                },
                SYNTHETIC_JWT_SECRET,
                algorithm="HS256",
            ),
            jwt.encode(
                {
                    "sub": str(uid),
                    "iss": "twiggy-genie",
                    "aud": "twiggy-genie-api",
                    "exp": int((now + timedelta(minutes=5)).timestamp()),
                },
                SYNTHETIC_JWT_SECRET,
                algorithm="HS512",
            ),
            # Missing exp
            jwt.encode(
                {"sub": str(uid), "iss": "twiggy-genie", "aud": "twiggy-genie-api"},
                SYNTHETIC_JWT_SECRET,
                algorithm="HS256",
            ),
            # Missing iss
            jwt.encode(
                {
                    "sub": str(uid),
                    "aud": "twiggy-genie-api",
                    "exp": int((now + timedelta(minutes=5)).timestamp()),
                },
                SYNTHETIC_JWT_SECRET,
                algorithm="HS256",
            ),
            # Missing aud
            jwt.encode(
                {
                    "sub": str(uid),
                    "iss": "twiggy-genie",
                    "exp": int((now + timedelta(minutes=5)).timestamp()),
                },
                SYNTHETIC_JWT_SECRET,
                algorithm="HS256",
            ),
            # Future iat
            jwt.encode(
                {
                    "sub": str(uid),
                    "iss": "twiggy-genie",
                    "aud": "twiggy-genie-api",
                    "iat": int((now + timedelta(minutes=5)).timestamp()),
                    "exp": int((now + timedelta(minutes=10)).timestamp()),
                },
                SYNTHETIC_JWT_SECRET,
                algorithm="HS256",
            ),
        ]
        for bad_tok in bad_tokens:
            with self.assertRaises(AppError) as ctx:
                decode_access_token(bad_tok)
            self.assertEqual(ctx.exception.status_code, 401)

        # Placeholder, short, missing, and DB-credential-reused JWT secrets rejected
        for bad_secret in (
            None,
            "too-short",
            "replace-with-a-strong-random-32-plus-byte-secret",
            "my-example-placeholder-secret-value-12345",
            "test_db_pw_123456789012345678901234567890",
        ):
            s = Settings(
                database_url="postgresql+asyncpg://u:test_db_pw_123456789012345678901234567890@localhost:5433/twiggy_genie_m12_test",
                jwt_secret=bad_secret,
            )
            with self.assertRaises(RuntimeError):
                s.require_jwt_secret()

    def test_05_rate_limiting_thresholds_window_and_concurrency(self) -> None:
        # 1. Deterministic clock + independent IP/bucket tests
        clock_now = [100.0]
        limiter = SlidingWindowRateLimiter(
            window_seconds=60.0, clock=lambda: clock_now[0]
        )

        async def _check_limiter() -> None:
            for _ in range(5):
                await limiter.check("register", "10.0.0.1", 5)
            with self.assertRaises(AppError) as ctx:
                await limiter.check("register", "10.0.0.1", 5)
            self.assertEqual(ctx.exception.status_code, 429)
            self.assertEqual(ctx.exception.code, "RATE_LIMITED")

            # Different IP and different endpoint are independent
            await limiter.check("register", "10.0.0.2", 5)
            await limiter.check("login", "10.0.0.1", 10)

            # Advance clock past 60s window -> allowed again
            clock_now[0] += 61.0
            await limiter.check("register", "10.0.0.1", 5)

            # Concurrent requests safely cap at limit
            limiter.clear()

            async def _attempt() -> str:
                try:
                    await limiter.check("register", "10.0.0.9", 5)
                    return "ok"
                except AppError:
                    return "429"

            results = await asyncio.gather(*[_attempt() for _ in range(8)])
            self.assertEqual(results.count("ok"), 5)
            self.assertEqual(results.count("429"), 3)

            # Bounded capacity never evicts active buckets; expired buckets release capacity
            cap_limiter = SlidingWindowRateLimiter(
                window_seconds=60.0, max_keys=2, clock=lambda: clock_now[0]
            )
            await cap_limiter.check("register", "10.0.1.1", 5)
            await cap_limiter.check("register", "10.0.1.2", 5)
            # Capacity full with active buckets -> new IP rejected
            with self.assertRaises(AppError) as cap_ctx:
                await cap_limiter.check("register", "10.0.1.3", 5)
            self.assertEqual(cap_ctx.exception.status_code, 429)
            # Existing active bucket retains its history and enforces limit
            for _ in range(4):
                await cap_limiter.check("register", "10.0.1.1", 5)
            with self.assertRaises(AppError):
                await cap_limiter.check("register", "10.0.1.1", 5)
            # Advance clock past 60s -> expired buckets pruned, new IP admitted
            clock_now[0] += 61.0
            await cap_limiter.check("register", "10.0.1.3", 5)

        asyncio.run(_check_limiter())

        # 2. HTTP endpoint rate limits (register=5/min, login=10/min)
        raw_jwt_msg = f"Failure with raw jwt eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9.eyJzdWIiOiIxMjMifQ.sig_val"
        self.assertNotIn("eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9", redact_sensitive_text(raw_jwt_msg))

        # Verify DB error classification in auth_service (connectivity -> 503, conflict -> 500)
        async def _op_conn_err():
            raise OperationalError("SELECT 1", {}, ConnectionRefusedError("down"))

        async def _op_tx_err():
            raise OperationalError("SELECT 1", {}, RuntimeError("deadlock"))

        class _MockSess:
            def __init__(self, fn):
                self._fn = fn

            async def execute(self, *_a, **_kw):
                await self._fn()

        async def _check_db_errs() -> None:
            with self.assertRaises(AppError) as c503:
                await authenticate_user(
                    _MockSess(_op_conn_err),  # type: ignore[arg-type]
                    type("Req", (), {"username": "x", "password": "y"})(),
                )
            self.assertEqual(c503.exception.status_code, 503)

            with self.assertRaises(OperationalError):
                await authenticate_user(
                    _MockSess(_op_tx_err),  # type: ignore[arg-type]
                    type("Req", (), {"username": "x", "password": "y"})(),
                )

        asyncio.run(_check_db_errs())

        with TestClient(self.app) as client:
            for idx in range(5):
                r = client.post(
                    "/api/auth/register",
                    json=self._register_payload(f"rl_user_{idx}"),
                )
                self.assertEqual(r.status_code, 201)
            r_reg_429 = client.post(
                "/api/auth/register", json=self._register_payload("rl_user_5")
            )
            self.assertEqual(r_reg_429.status_code, 429)
            self.assertEqual(r_reg_429.json()["error"]["code"], "RATE_LIMITED")

            for _ in range(10):
                r_l = client.post(
                    "/api/auth/login",
                    json={"username": "rl_user_0", "password": "wrong_password!"},
                )
                self.assertEqual(r_l.status_code, 401)
            r_login_429 = client.post(
                "/api/auth/login",
                json={"username": "rl_user_0", "password": "wrong_password!"},
            )
            self.assertEqual(r_login_429.status_code, 429)
            self.assertEqual(r_login_429.json()["error"]["code"], "RATE_LIMITED")

    def test_06_sqlalchemy_descendant_logging_and_openapi_scope(self) -> None:
        configure_logging("INFO")
        for desc_name in (
            "sqlalchemy.engine.Engine",
            "sqlalchemy.pool.impl.AsyncAdaptedQueuePool",
        ):
            target = logging.getLogger(desc_name)
            cap = io.StringIO()
            h = logging.StreamHandler(cap)
            prev_lvl, prev_prop = target.level, target.propagate
            target.setLevel(logging.INFO)
            target.propagate = False
            target.addHandler(h)
            try:
                target.info(
                    "hash=$argon2id$v=19$m=65536$abc$xyz password=synth_pw_log Bearer tok_log_1"
                )
            finally:
                target.removeHandler(h)
                target.setLevel(prev_lvl)
                target.propagate = prev_prop
            out = cap.getvalue()
            self.assertNotIn("synth_pw_log", out)
            self.assertNotIn("tok_log_1", out)
            self.assertNotIn("$argon2id$", out)

        raw_jwt_msg = f"Failure with raw jwt eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9.eyJzdWIiOiIxMjMifQ.sig_val"
        self.assertNotIn("eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9", redact_sensitive_text(raw_jwt_msg))

        # Verify DB error classification in auth_service (connectivity -> 503, conflict -> 500)
        async def _op_conn_err():
            raise OperationalError("SELECT 1", {}, ConnectionRefusedError("down"))

        async def _op_tx_err():
            raise OperationalError("SELECT 1", {}, RuntimeError("deadlock"))

        class _MockSess:
            def __init__(self, fn):
                self._fn = fn

            async def execute(self, *_a, **_kw):
                await self._fn()

        async def _check_db_errs() -> None:
            with self.assertRaises(AppError) as c503:
                await authenticate_user(
                    _MockSess(_op_conn_err),  # type: ignore[arg-type]
                    type("Req", (), {"username": "x", "password": "y"})(),
                )
            self.assertEqual(c503.exception.status_code, 503)

            with self.assertRaises(OperationalError):
                await authenticate_user(
                    _MockSess(_op_tx_err),  # type: ignore[arg-type]
                    type("Req", (), {"username": "x", "password": "y"})(),
                )

        asyncio.run(_check_db_errs())

        with TestClient(self.app) as client:
            paths = sorted(client.get("/openapi.json").json()["paths"].keys())
            self.assertEqual(
                paths,
                [
                    "/api/auth/login",
                    "/api/auth/register",
                    "/api/cart",
                    "/api/cart/items",
                    "/api/cart/items/{dish_id}",
                    "/api/chat",
                    "/api/eval/token",
                    "/api/health",
                    "/api/health/db",
                    "/api/me",
                    "/api/orders",
                    "/api/orders/confirmations/{confirmation_id}/consent",
                    "/api/orders/preview",
                    "/api/orders/{id}",
                    "/api/orders/{id}/cancel",
                    "/api/restaurants",
                    "/api/restaurants/{id}",
                    "/api/restaurants/{id}/menu",
                ],
            )

    def test_07_jwt_env_isolation_and_restore(self) -> None:
        external_overrides = {
            "JWT_SECRET": "external-dev-secret-key-that-must-not-leak-32chars!",
            "JWT_ISSUER": "external-dev-issuer",
            "JWT_AUDIENCE": "external-dev-audience",
            "JWT_ALGORITHM": "HS256",
            "JWT_TTL_SECONDS": "9999",
        }
        with patch.dict(os.environ, external_overrides, clear=False):
            # Simulate isolated fixture setup over differing external JWT settings
            saved = {k: os.environ.get(k) for k in _ISOLATED_ENV_KEYS}
            try:
                os.environ["JWT_SECRET"] = SYNTHETIC_JWT_SECRET
                os.environ["JWT_ISSUER"] = SYNTHETIC_JWT_ISSUER
                os.environ["JWT_AUDIENCE"] = SYNTHETIC_JWT_AUDIENCE
                os.environ["JWT_ALGORITHM"] = SYNTHETIC_JWT_ALGORITHM
                os.environ["JWT_TTL_SECONDS"] = SYNTHETIC_JWT_TTL_SECONDS
                get_settings.cache_clear()

                s = get_settings()
                self.assertEqual(s.jwt_issuer, SYNTHETIC_JWT_ISSUER)
                self.assertEqual(s.jwt_audience, SYNTHETIC_JWT_AUDIENCE)
                self.assertEqual(s.jwt_algorithm, SYNTHETIC_JWT_ALGORITHM)
                self.assertEqual(s.jwt_ttl_seconds, 3600)

                uid = uuid4()
                tok, ttl = create_access_token(uid)
                self.assertEqual(ttl, 3600)
                self.assertEqual(decode_access_token(tok), uid)
            finally:
                for k, v in saved.items():
                    if v is None:
                        os.environ.pop(k, None)
                    else:
                        os.environ[k] = v
                get_settings.cache_clear()

            # Verify external settings were restored cleanly
            for k, v in external_overrides.items():
                self.assertEqual(os.environ.get(k), v)
        get_settings.cache_clear()

    def test_08_logging_confidentiality_descendants_and_late_handlers(self) -> None:
        configure_logging("INFO")
        synth_pw = "synth_pw_log_987!"
        synth_hash = "$argon2id$v=19$m=65536,t=3,p=4$c2FsdHZhbHVl$aGFzaHZhbHVl"
        synth_jwt = "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9.eyJzdWIiOiIxMjMifQ.sig_val_abc"

        # 1. Application child logger propagates to app-managed JSON handler
        app_logger = logging.getLogger("twiggy_genie")
        late_stream = io.StringIO()
        late_handler = logging.StreamHandler(late_stream)
        late_handler.setFormatter(app_logger.handlers[0].formatter)
        register_logging_handler(late_handler, "twiggy_genie")

        # 2. Unrelated third-party root handler must remain unmodified
        root_logger = logging.getLogger()
        third_party_stream = io.StringIO()
        third_party_handler = logging.StreamHandler(third_party_stream)
        root_logger.addHandler(third_party_handler)
        try:
            configure_logging("INFO")
            self.assertEqual(len(third_party_handler.filters), 0)

            child_logger = logging.getLogger("twiggy_genie.auth.descendant_test")
            child_logger.info(
                "password=%s hash=%s token=%s", synth_pw, synth_hash, synth_jwt
            )
            try:
                raise RuntimeError(
                    f"Exception password={synth_pw} hash={synth_hash} Bearer {synth_jwt}"
                )
            except RuntimeError:
                child_logger.exception("Auth failure for password=%s", synth_pw)
        finally:
            app_logger.removeHandler(late_handler)
            root_logger.removeHandler(third_party_handler)

        lines = [ln for ln in late_stream.getvalue().splitlines() if ln.strip()]
        self.assertEqual(len(lines), 2)
        for line in lines:
            parsed = json.loads(line)
            self.assertIn("timestamp", parsed)
            self.assertIn("logger", parsed)
            self.assertNotIn(synth_pw, line)
            self.assertNotIn(synth_hash, line)
            self.assertNotIn(synth_jwt, line)

        # 3. SQLAlchemy engine & pool descendants via late-registered handlers
        for parent_name, desc_name in (
            ("sqlalchemy.engine.Engine", "sqlalchemy.engine.Engine.test_descendant"),
            (
                "sqlalchemy.pool.impl.AsyncAdaptedQueuePool",
                "sqlalchemy.pool.impl.AsyncAdaptedQueuePool.test_descendant",
            ),
        ):
            parent = logging.getLogger(parent_name)
            desc = logging.getLogger(desc_name)
            cap = io.StringIO()
            h = logging.StreamHandler(cap)
            register_logging_handler(h, parent_name)
            prev_lvl, prev_prop = parent.level, parent.propagate
            parent.setLevel(logging.INFO)
            parent.propagate = False
            try:
                desc.info(
                    "password=%s hash=%s Bearer %s", synth_pw, synth_hash, synth_jwt
                )
            finally:
                parent.removeHandler(h)
                parent.setLevel(prev_lvl)
                parent.propagate = prev_prop
            out = cap.getvalue()
            self.assertNotIn(synth_pw, out)
            self.assertNotIn(synth_hash, out)
            self.assertNotIn(synth_jwt, out)

        # 4. Uvicorn access-log 5-tuple formatting preserved and query redacted
        uv_access = logging.getLogger("uvicorn.access")
        uv_cap = io.StringIO()
        uv_h = logging.StreamHandler(uv_cap)
        uv_h.setFormatter(logging.Formatter("%(message)s"))
        register_logging_handler(uv_h, "uvicorn.access")
        prev_uv_lvl, prev_uv_prop = uv_access.level, uv_access.propagate
        uv_access.setLevel(logging.INFO)
        uv_access.propagate = False
        try:
            uv_access.info(
                '%s - "%s %s HTTP/%s" %d',
                "127.0.0.1:5000",
                "GET",
                f"/api/health?token={synth_jwt}",
                "1.1",
                200,
            )
        finally:
            uv_access.removeHandler(uv_h)
            uv_access.setLevel(prev_uv_lvl)
            uv_access.propagate = prev_uv_prop
        uv_out = uv_cap.getvalue()
        self.assertIn("200", uv_out)
        self.assertIn("[REDACTED_QUERY]", uv_out)
        self.assertNotIn(synth_jwt, uv_out)

    def test_08b_access_log_exception_and_alt_jwt_redaction(self) -> None:
        configure_logging("INFO")
        synth_pw = "synth_access_pw_456!"
        synth_hash = "$argon2id$v=19$m=65536,t=3,p=4$c2FsdA$aGFzaA"
        # Alternative JSON headers that do NOT start with literal 'eyJ'
        alt_hdr_1 = (
            base64.urlsafe_b64encode(b' {"alg":"HS256","typ":"JWT"}')
            .rstrip(b"=")
            .decode("ascii")
        )
        alt_hdr_2 = (
            base64.urlsafe_b64encode(b'\n{ "alg": "HS256" }')
            .rstrip(b"=")
            .decode("ascii")
        )
        alt_payload = (
            base64.urlsafe_b64encode(b'{"sub":"123"}').rstrip(b"=").decode("ascii")
        )
        alt_jwt_1 = f"{alt_hdr_1}.{alt_payload}.sig_alt_1"
        alt_jwt_2 = f"{alt_hdr_2}.{alt_payload}.sig_alt_2"
        self.assertFalse(alt_jwt_1.startswith("eyJ"))
        self.assertFalse(alt_jwt_2.startswith("eyJ"))

        self.assertEqual(
            redact_sensitive_text(f"tok1={alt_jwt_1} tok2={alt_jwt_2}"),
            "tok1=[REDACTED_JWT] tok2=[REDACTED_JWT]",
        )
        # Non-JWT dotted strings must not be over-redacted
        self.assertEqual(redact_sensitive_text("version=1.2.3"), "version=1.2.3")

        uv_access = logging.getLogger("uvicorn.access")
        uv_child = logging.getLogger("uvicorn.access.child_test")
        prev_uv_lvl, prev_uv_prop = uv_access.level, uv_access.propagate
        uv_access.setLevel(logging.INFO)
        uv_access.propagate = False

        std_cap = io.StringIO()
        std_h = logging.StreamHandler(std_cap)
        std_h.setFormatter(logging.Formatter("%(message)s"))
        register_logging_handler(std_h, "uvicorn.access")

        json_cap = io.StringIO()
        json_h = logging.StreamHandler(json_cap)
        json_h.setFormatter(StructuredJsonFormatter())
        register_logging_handler(json_h, "uvicorn.access")

        try:
            # 1. Normal 5-tuple access log
            uv_access.info(
                '%s - "%s %s HTTP/%s" %d',
                "127.0.0.1:5000",
                "GET",
                f"/api/health?token={alt_jwt_1}",
                "1.1",
                200,
            )
            # 2. Access log from descendant with exc_info
            try:
                raise RuntimeError(
                    f"Access fail password={synth_pw} hash={synth_hash} jwt={alt_jwt_1}"
                )
            except RuntimeError:
                uv_child.exception(
                    '%s - "%s %s HTTP/%s" %d',
                    "127.0.0.1:5001",
                    "POST",
                    f"/api/auth/login?secret={alt_jwt_2}",
                    "1.1",
                    500,
                )
            # 3. Access log with cached exc_text
            rec = uv_access.makeRecord(
                "uvicorn.access",
                logging.ERROR,
                __file__,
                1,
                '%s - "%s %s HTTP/%s" %d',
                ("127.0.0.1:5002", "GET", "/api/health", "1.1", 500),
                None,
            )
            rec.exc_text = (
                f"Traceback cached password={synth_pw} hash={synth_hash} {alt_jwt_2}"
            )
            uv_access.handle(rec)
        finally:
            uv_access.removeHandler(std_h)
            uv_access.removeHandler(json_h)
            uv_access.setLevel(prev_uv_lvl)
            uv_access.propagate = prev_uv_prop

        std_out = std_cap.getvalue()
        self.assertIn("200", std_out)
        self.assertIn("500", std_out)
        self.assertIn("[REDACTED_QUERY]", std_out)
        for secret in (synth_pw, synth_hash, alt_jwt_1, alt_jwt_2):
            self.assertNotIn(secret, std_out)

        json_lines = [ln for ln in json_cap.getvalue().splitlines() if ln.strip()]
        self.assertEqual(len(json_lines), 3)
        for line in json_lines:
            parsed = json.loads(line)
            self.assertIn("message", parsed)
            for secret in (synth_pw, synth_hash, alt_jwt_1, alt_jwt_2):
                self.assertNotIn(secret, line)

    def test_09_db_error_classification(self) -> None:
        # Genuine connectivity / availability failures -> True
        for conn_exc in (
            ConnectionRefusedError("refused"),
            TimeoutError("timed out"),
            SQLTimeoutError("pool timeout"),
            asyncpg.PostgresConnectionError("conn err"),
            asyncpg.ConnectionDoesNotExistError("closed"),
            asyncpg.CannotConnectNowError("starting up"),
            asyncpg.TooManyConnectionsError("max conns"),
            asyncpg.AdminShutdownError("shutdown"),
            asyncpg.CrashShutdownError("crash"),
            OperationalError("SELECT 1", {}, ConnectionResetError("reset")),
            SQLInterfaceError("SELECT 1", {}, asyncpg.ConnectionDoesNotExistError("lost")),
        ):
            self.assertTrue(
                is_db_connectivity_error(conn_exc),
                f"Expected connectivity=True for {type(conn_exc).__name__}",
            )

        # Non-connectivity errors (cancellation, invalid usage, conflicts, programming, integrity) -> False
        for non_conn_exc in (
            asyncio.CancelledError(),
            asyncpg.QueryCanceledError("statement timeout"),
            asyncpg.InterfaceError("another operation is in progress"),
            asyncpg.DeadlockDetectedError("deadlock"),
            asyncpg.SerializationError("serialization failure"),
            asyncpg.UndefinedTableError("missing table"),
            asyncpg.UniqueViolationError("duplicate key"),
            ValueError("invalid request"),
            OperationalError("SELECT 1", {}, asyncpg.QueryCanceledError("canceled")),
            OperationalError("SELECT 1", {}, asyncpg.DeadlockDetectedError("deadlock")),
            SQLInterfaceError("SELECT 1", {}, asyncpg.InterfaceError("overlapping op")),
            IntegrityError("INSERT", {}, asyncpg.UniqueViolationError("dup")),
        ):
            self.assertFalse(
                is_db_connectivity_error(non_conn_exc),
                f"Expected connectivity=False for {type(non_conn_exc).__name__}",
            )

        # /api/health/db returns 503 on bounded timeout
        async def _slow_db():
            class _SlowSess:
                async def execute(self, *_a, **_kw):
                    await asyncio.sleep(5.0)

            yield _SlowSess()

        self.app.dependency_overrides[get_db] = _slow_db
        with patch.object(get_settings(), "db_health_timeout_seconds", 0.05):
            with TestClient(self.app) as client:
                r = client.get("/api/health/db")
                self.assertEqual(r.status_code, 503)
                self.assertEqual(r.json()["error"]["code"], "DATABASE_UNAVAILABLE")
        self.app.dependency_overrides.clear()

    def test_10_url_encoded_db_password_check(self) -> None:
        # Normal DB password reused as JWT_SECRET -> rejected without credential leakage
        normal_pw = "synthetic_normal_db_pw_32_chars_plus!"
        s_normal = Settings(
            database_url=f"postgresql+asyncpg://u:{normal_pw}@localhost:5433/twiggy_genie_m12_test",
            jwt_secret=normal_pw,
        )
        with self.assertRaises(RuntimeError) as ctx_norm:
            s_normal.require_jwt_secret()
        self.assertNotIn(normal_pw, str(ctx_norm.exception))

        # Percent-encoded DB password reused as decoded JWT_SECRET -> rejected without double decoding
        encoded_pw = "synth%40pw%2520with_32_chars_minimum_len"
        decoded_pw = "synth@pw%20with_32_chars_minimum_len"
        s_enc = Settings(
            database_url=f"postgresql+asyncpg://u:{encoded_pw}@localhost:5433/twiggy_genie_m12_test",
            jwt_secret=decoded_pw,
        )
        with self.assertRaises(RuntimeError) as ctx_enc:
            s_enc.require_jwt_secret()
        self.assertNotIn(decoded_pw, str(ctx_enc.exception))
        self.assertNotIn(encoded_pw, str(ctx_enc.exception))

        # Dedicated independent JWT_SECRET -> accepted
        independent_secret = "independent-strong-jwt-secret-32-chars-minimum!"
        s_ok = Settings(
            database_url=f"postgresql+asyncpg://u:{encoded_pw}@localhost:5433/twiggy_genie_m12_test",
            jwt_secret=independent_secret,
        )
        self.assertEqual(s_ok.require_jwt_secret(), independent_secret)

        # Malformed DATABASE_URL -> rejected without credential leakage
        malformed_url = "not-a-valid-url://u:secret_leak_check_32_chars@bad"
        s_malformed = Settings(
            database_url=malformed_url,
            jwt_secret=independent_secret,
        )
        with self.assertRaises(RuntimeError) as ctx_mal:
            s_malformed.require_jwt_secret()
        self.assertNotIn("secret_leak_check_32_chars", str(ctx_mal.exception))

    def test_11_malformed_jwt_iat_handling(self) -> None:
        uid = uuid4()
        fixed_now = datetime(2026, 6, 15, 12, 0, 0, tzinfo=timezone.utc)
        fixed_now_int = int(fixed_now.timestamp())
        exp_ts = fixed_now_int + 300

        class _FixedDatetime(datetime):
            @classmethod
            def now(cls, tz=None):
                if tz is None:
                    return fixed_now.replace(tzinfo=None)
                return fixed_now.astimezone(tz)

        with (
            patch("app.core.security.datetime", _FixedDatetime),
            patch("jwt.api_jwt.datetime", _FixedDatetime),
        ):
            valid_tok, _ = create_access_token(uid)
            self.assertEqual(decode_access_token(valid_tok), uid)
            valid_claims = jwt.decode(
                valid_tok,
                SYNTHETIC_JWT_SECRET,
                algorithms=[SYNTHETIC_JWT_ALGORITHM],
                issuer=SYNTHETIC_JWT_ISSUER,
                audience=SYNTHETIC_JWT_AUDIENCE,
            )
            self.assertIs(type(valid_claims["iat"]), int)
            self.assertEqual(valid_claims["iat"], fixed_now_int)

            # Exact boundary checks: fixed_now - 1 and fixed_now accepted
            for ok_iat in (fixed_now_int - 1, fixed_now_int):
                ok_tok = jwt.encode(
                    {
                        "sub": str(uid),
                        "iss": SYNTHETIC_JWT_ISSUER,
                        "aud": SYNTHETIC_JWT_AUDIENCE,
                        "iat": ok_iat,
                        "exp": exp_ts,
                    },
                    SYNTHETIC_JWT_SECRET,
                    algorithm=SYNTHETIC_JWT_ALGORITHM,
                )
                self.assertEqual(decode_access_token(ok_tok), uid)

            invalid_iats: list[object] = [
                "not-a-number",
                "123",
                True,
                False,
                [],
                {},
                None,
                fixed_now_int + 0.5,  # fractional future within current second
                fixed_now_int - 0.5,  # fractional past
                fixed_now.timestamp() - 10.25,  # fractional past
                float("nan"),
                float("inf"),
                float("-inf"),
                -1,
                -(10**400),
                10**400,
                2**63,
                fixed_now_int + 1,  # strict future second
                fixed_now_int + 300,  # future minutes
            ]
            for bad_iat in invalid_iats:
                tok = jwt.encode(
                    {
                        "sub": str(uid),
                        "iss": SYNTHETIC_JWT_ISSUER,
                        "aud": SYNTHETIC_JWT_AUDIENCE,
                        "iat": bad_iat,
                        "exp": exp_ts,
                    },
                    SYNTHETIC_JWT_SECRET,
                    algorithm=SYNTHETIC_JWT_ALGORITHM,
                )
                with self.assertRaises(AppError) as ctx:
                    decode_access_token(tok)
                self.assertEqual(ctx.exception.status_code, 401)
                self.assertEqual(ctx.exception.code, "UNAUTHENTICATED")
                self.assertEqual(ctx.exception.headers, {"WWW-Authenticate": "Bearer"})


if __name__ == "__main__":
    unittest.main()
