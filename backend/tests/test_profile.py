import asyncio
from datetime import datetime, timedelta, timezone
import io
import logging
import os
from pathlib import Path
import sys
import unittest
from unittest.mock import patch
from uuid import UUID, uuid4

import asyncpg
from fastapi.testclient import TestClient
import jwt
from sqlalchemy import delete, event, select, text, update
from sqlalchemy.exc import OperationalError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

BACKEND_DIR = Path(__file__).resolve().parents[1]
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

import app.db.session as db_session  # noqa: E402
from app.api.deps import get_current_user  # noqa: E402
from app.core.config import get_settings  # noqa: E402
from app.core.errors import AppError  # noqa: E402
from app.core.logging import configure_logging, register_logging_handler  # noqa: E402
from app.core.rate_limit import auth_rate_limiter  # noqa: E402
from app.core.security import create_access_token  # noqa: E402
from app.main import create_app  # noqa: E402
from app.models import DietEnum, User, UserAllergen, UserProfile  # noqa: E402
from app.schemas.profile import ProfileUpdateRequest  # noqa: E402
from app.services.profile_service import (  # noqa: E402
    get_user_with_profile,
    update_user_profile,
)
from app.services.seed_service import ALLERGEN_LABELS  # noqa: E402
from tests.test_db_schema import APPROVED_TEST_DB, validate_test_database_url  # noqa: E402

SYNTHETIC_JWT_SECRET = "synthetic-profile-jwt-secret-key-at-least-32-bytes!"
SYNTHETIC_JWT_ISSUER = "twiggy-genie"
SYNTHETIC_JWT_AUDIENCE = "twiggy-genie-api"
SYNTHETIC_JWT_ALGORITHM = "HS256"
SYNTHETIC_JWT_TTL_SECONDS = "3600"
SYNTHETIC_REGISTER_RATE_LIMIT = "50"
SYNTHETIC_LOGIN_RATE_LIMIT = "50"

_ISOLATED_ENV_KEYS = (
    "DATABASE_URL",
    "JWT_SECRET",
    "JWT_ISSUER",
    "JWT_AUDIENCE",
    "JWT_ALGORITHM",
    "JWT_TTL_SECONDS",
    "AUTH_RATE_LIMIT_REGISTER_PER_MIN",
    "AUTH_RATE_LIMIT_LOGIN_PER_MIN",
)


class _InjectedFlushError(RuntimeError):
    """Dedicated sentinel exception for deterministic mid-transaction rollback tests."""


async def _wait_for_db_lock_waiter(engine, timeout_seconds: float = 5.0) -> None:
    """Poll pg_locks until at least one backend on current_database() is waiting on a lock."""
    deadline = asyncio.get_running_loop().time() + timeout_seconds
    async_stmt = text(
        "SELECT COUNT(*) FROM pg_locks l "
        "JOIN pg_stat_activity a ON a.pid = l.pid "
        "WHERE a.datname = current_database() AND NOT l.granted"
    )
    while asyncio.get_running_loop().time() < deadline:
        async with engine.connect() as conn:
            waiting = (await conn.execute(async_stmt)).scalar_one()
        if waiting >= 1:
            return
        await asyncio.sleep(0.02)
    raise AssertionError("Timed out waiting for PostgreSQL lock contention in pg_locks.")


class TestUserProfileAndAuthorization(unittest.TestCase):
    """M2.3 bearer auth dependency, GET /api/me, PATCH /api/me, concurrency, and isolation tests."""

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
            os.environ["AUTH_RATE_LIMIT_REGISTER_PER_MIN"] = SYNTHETIC_REGISTER_RATE_LIMIT
            os.environ["AUTH_RATE_LIMIT_LOGIN_PER_MIN"] = SYNTHETIC_LOGIN_RATE_LIMIT
            get_settings.cache_clear()
            asyncio.run(db_session.reset_db_state_async())
        except Exception:
            cls._restore_env()
            raise

    @classmethod
    def _restore_env(cls) -> None:
        try:
            prev_env = getattr(cls, "_prev_env", {})
            for key in _ISOLATED_ENV_KEYS:
                prev_val = prev_env.get(key)
                if prev_val is None:
                    os.environ.pop(key, None)
                else:
                    os.environ[key] = prev_val
        finally:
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
        try:
            auth_rate_limiter.clear()
            if hasattr(self, "app"):
                self.app.dependency_overrides.clear()
            asyncio.run(self._clean_users())
        finally:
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

    def _register_and_login(
        self,
        client: TestClient,
        username: str = "alice_profile",
        password: str = "StrongPass!123",
        **overrides: object,
    ) -> tuple[dict, str]:
        payload: dict[str, object] = {
            "username": username,
            "password": password,
            "diet": "veg",
            "allergens": ["peanut"],
            "city": "Bengaluru",
            "budget": 350,
            "address_line": "12 MG Road",
            "lat": None,
            "lng": None,
        }
        payload.update(overrides)
        reg = client.post("/api/auth/register", json=payload)
        self.assertEqual(reg.status_code, 201, reg.text)
        login = client.post(
            "/api/auth/login", json={"username": username, "password": password}
        )
        self.assertEqual(login.status_code, 200, login.text)
        return reg.json(), login.json()["token"]

    def _read_db_snapshot(self, user_id_str: str) -> dict[str, object]:
        async def _fetch() -> dict[str, object]:
            eng = create_async_engine(self.test_url)
            sf = async_sessionmaker(eng, class_=AsyncSession, expire_on_commit=False)
            try:
                async with sf() as s:
                    prof = (
                        await s.execute(
                            select(UserProfile).where(UserProfile.user_id == user_id_str)
                        )
                    ).scalar_one()
                    codes = (
                        await s.execute(
                            select(UserAllergen.allergen_code)
                            .where(UserAllergen.user_id == user_id_str)
                            .order_by(UserAllergen.allergen_code)
                        )
                    ).scalars().all()
                    return {
                        "user_id": str(prof.user_id),
                        "diet": prof.diet,
                        "city": prof.city,
                        "budget_max": prof.budget_max,
                        "address_line": prof.address_line,
                        "lat": prof.lat,
                        "lng": prof.lng,
                        "updated_at": prof.updated_at,
                        "allergens": list(codes),
                    }
            finally:
                await eng.dispose()

        return asyncio.run(_fetch())

    def test_01_auth_missing_wrong_scheme_and_malformed_tokens(self) -> None:
        with TestClient(self.app) as client:
            reg_body, token = self._register_and_login(client)
            uid = reg_body["user"]["id"]
            now_int = int(datetime.now(timezone.utc).timestamp())

            invalid_headers: list[dict[str, str]] = [
                {},
                {"Authorization": "Basic dXNlcjpwYXNz"},
                {"Authorization": f"Token {token}"},
                {"Authorization": "Bearer"},
                {"Authorization": "Bearer   "},
                {"Authorization": "Bearer not.a.jwt"},
                {"Authorization": f"Bearer {token} extra"},
                {
                    "Authorization": "Bearer "
                    + jwt.encode(
                        {
                            "sub": uid,
                            "iss": SYNTHETIC_JWT_ISSUER,
                            "aud": SYNTHETIC_JWT_AUDIENCE,
                            "iat": now_int - 600,
                            "exp": now_int - 10,
                        },
                        SYNTHETIC_JWT_SECRET,
                        algorithm="HS256",
                    )
                },
                {
                    "Authorization": "Bearer "
                    + jwt.encode(
                        {
                            "sub": uid,
                            "iss": "wrong-issuer",
                            "aud": SYNTHETIC_JWT_AUDIENCE,
                            "iat": now_int,
                            "exp": now_int + 300,
                        },
                        SYNTHETIC_JWT_SECRET,
                        algorithm="HS256",
                    )
                },
                {
                    "Authorization": "Bearer "
                    + jwt.encode(
                        {
                            "sub": uid,
                            "iss": SYNTHETIC_JWT_ISSUER,
                            "aud": "wrong-audience",
                            "iat": now_int,
                            "exp": now_int + 300,
                        },
                        SYNTHETIC_JWT_SECRET,
                        algorithm="HS256",
                    )
                },
                {
                    "Authorization": "Bearer "
                    + jwt.encode(
                        {
                            "sub": uid,
                            "iss": SYNTHETIC_JWT_ISSUER,
                            "aud": SYNTHETIC_JWT_AUDIENCE,
                            "iat": now_int + 120,
                            "exp": now_int + 600,
                        },
                        SYNTHETIC_JWT_SECRET,
                        algorithm="HS256",
                    )
                },
                {
                    "Authorization": "Bearer "
                    + jwt.encode(
                        {
                            "sub": uid,
                            "iss": SYNTHETIC_JWT_ISSUER,
                            "aud": SYNTHETIC_JWT_AUDIENCE,
                            "iat": now_int,
                            "exp": now_int + 300,
                        },
                        "wrong-signing-secret-with-at-least-32-characters!",
                        algorithm="HS256",
                    )
                },
                {
                    "Authorization": "Bearer "
                    + jwt.encode(
                        {
                            "sub": uid,
                            "iss": SYNTHETIC_JWT_ISSUER,
                            "aud": SYNTHETIC_JWT_AUDIENCE,
                            "iat": now_int,
                            "exp": now_int + 300,
                        },
                        SYNTHETIC_JWT_SECRET,
                        algorithm="HS512",
                    )
                },
            ]

            for hdrs in invalid_headers:
                for method, body in (("GET", None), ("PATCH", {"budget": 500})):
                    resp = (
                        client.get("/api/me", headers=hdrs)
                        if method == "GET"
                        else client.patch("/api/me", headers=hdrs, json=body)
                    )
                    self.assertEqual(resp.status_code, 401, f"{method} {hdrs} -> {resp.text}")
                    self.assertEqual(resp.json()["error"]["code"], "UNAUTHENTICATED")
                    self.assertEqual(resp.headers.get("www-authenticate"), "Bearer")

            r_upper = client.get("/api/me", headers={"Authorization": f"Bearer {token}"})
            r_lower = client.get("/api/me", headers={"Authorization": f"bearer {token}"})
            self.assertEqual(r_upper.status_code, 200)
            self.assertEqual(r_lower.status_code, 200)
            self.assertEqual(r_upper.json(), r_lower.json())

    def test_02_nonexistent_user_missing_profile_and_db_errors(self) -> None:
        ghost_token, _ = create_access_token(uuid4())
        ghost_hdr = {"Authorization": f"Bearer {ghost_token}"}
        with TestClient(self.app) as client:
            for resp in (
                client.get("/api/me", headers=ghost_hdr),
                client.patch("/api/me", headers=ghost_hdr, json={"budget": 400}),
            ):
                self.assertEqual(resp.status_code, 401)
                self.assertEqual(resp.json()["error"]["code"], "UNAUTHENTICATED")
                self.assertEqual(resp.headers.get("www-authenticate"), "Bearer")

        async def _insert_orphan_user() -> str:
            eng = create_async_engine(self.test_url)
            sf = async_sessionmaker(eng, class_=AsyncSession, expire_on_commit=False)
            try:
                async with sf() as s:
                    async with s.begin():
                        u = User(username="orphan_user", password_hash="$argon2id$x")
                        s.add(u)
                        await s.flush()
                        return str(u.id)
            finally:
                await eng.dispose()

        orphan_id = asyncio.run(_insert_orphan_user())
        orphan_token, _ = create_access_token(UUID(orphan_id))
        orphan_hdr = {"Authorization": f"Bearer {orphan_token}"}
        with TestClient(self.app, raise_server_exceptions=False) as client:
            for resp in (
                client.get("/api/me", headers=orphan_hdr),
                client.patch("/api/me", headers=orphan_hdr, json={"budget": 400}),
            ):
                self.assertEqual(resp.status_code, 500)
                self.assertEqual(resp.json()["error"]["code"], "INTERNAL_ERROR")
                self.assertNotIn("profile", resp.text.lower())

        with TestClient(self.app, raise_server_exceptions=False) as client:
            _, token = self._register_and_login(client, username="err_user")
            auth_hdr = {"Authorization": f"Bearer {token}"}

            with patch(
                "app.api.deps.get_user_with_profile",
                side_effect=OperationalError("SELECT 1", {}, ConnectionRefusedError("down")),
            ):
                r503 = client.get("/api/me", headers=auth_hdr)
                self.assertEqual(r503.status_code, 503)
                self.assertEqual(r503.json()["error"]["code"], "DATABASE_UNAVAILABLE")

            with patch(
                "app.api.deps.get_user_with_profile",
                side_effect=OperationalError(
                    "SELECT 1", {}, asyncpg.DeadlockDetectedError("deadlock")
                ),
            ):
                r500 = client.get("/api/me", headers=auth_hdr)
                self.assertEqual(r500.status_code, 500)
                self.assertEqual(r500.json()["error"]["code"], "INTERNAL_ERROR")

        async def _check_update_db_errs() -> None:
            class _FailSess:
                def __init__(self, exc: Exception) -> None:
                    self._exc = exc

                def begin(self):
                    exc = self._exc

                    class _Ctx:
                        async def __aenter__(self_inner):
                            raise exc

                        async def __aexit__(self_inner, *_a):
                            return False

                    return _Ctx()

            with self.assertRaises(AppError) as c503:
                await update_user_profile(
                    _FailSess(OperationalError("SELECT", {}, ConnectionRefusedError("down"))),  # type: ignore[arg-type]
                    uuid4(),
                    ProfileUpdateRequest(budget=200),
                )
            self.assertEqual(c503.exception.status_code, 503)

            with self.assertRaises(OperationalError):
                await update_user_profile(
                    _FailSess(OperationalError("SELECT", {}, asyncpg.DeadlockDetectedError("deadlock"))),  # type: ignore[arg-type]
                    uuid4(),
                    ProfileUpdateRequest(budget=200),
                )

        asyncio.run(_check_update_db_errs())

    def test_03_get_me_contract_snapshot_and_two_user_isolation(self) -> None:
        with TestClient(self.app) as client:
            alice_reg, alice_tok = self._register_and_login(
                client,
                username="alice_one",
                diet="veg",
                allergens=["soy", "dairy", "peanut"],
                city="Bengaluru",
                budget=350,
                address_line="12 MG Road",
            )
            bob_reg, bob_tok = self._register_and_login(
                client,
                username="bob_two",
                diet="nonveg",
                allergens=["shellfish"],
                city="Pune",
                budget=900,
                address_line="44 FC Road",
                lat=18.5204,
                lng=73.8567,
            )

            self.assertEqual(set(alice_reg.keys()), {"user"})

            alice_resp = client.get(
                f"/api/me?user_id={bob_reg['user']['id']}&username=bob_two",
                headers={"Authorization": f"Bearer {alice_tok}"},
            )
            self.assertEqual(alice_resp.status_code, 200)
            alice_body = alice_resp.json()
            self.assertEqual(set(alice_body.keys()), {"id", "username", "profile"})
            self.assertEqual(alice_body["id"], alice_reg["user"]["id"])
            self.assertEqual(alice_body["username"], "alice_one")
            self.assertEqual(
                alice_body["profile"],
                {
                    "diet": "veg",
                    "allergens": ["dairy", "peanut", "soy"],
                    "city": "Bengaluru",
                    "budget": 350,
                    "lat": None,
                    "lng": None,
                },
            )
            self.assertNotIn("address_line", alice_body["profile"])
            for forbidden in ("password", "argon2", SYNTHETIC_JWT_SECRET, "role"):
                self.assertNotIn(forbidden, alice_resp.text.lower())

            bob_resp = client.get(
                "/api/me", headers={"Authorization": f"Bearer {bob_tok}"}
            )
            self.assertEqual(bob_resp.status_code, 200)
            self.assertEqual(bob_resp.json()["id"], bob_reg["user"]["id"])
            self.assertEqual(bob_resp.json()["profile"]["city"], "Pune")

        # M-02: Verify GET profile+allergens executes as exactly ONE SQL statement
        # (single MVCC snapshot, preventing mixed reads under READ COMMITTED).
        alice_uid = UUID(alice_reg["user"]["id"])

        async def _verify_single_statement_snapshot() -> None:
            eng = create_async_engine(self.test_url)
            sf = async_sessionmaker(eng, class_=AsyncSession, expire_on_commit=False)
            sql_count = [0]

            def _count_sql(*_args, **_kwargs) -> None:
                sql_count[0] += 1

            event.listen(eng.sync_engine, "before_cursor_execute", _count_sql)
            try:
                async with sf() as s_get, sf() as s_writer:
                    # Writer begins and flushes BOTH diet + allergen change (uncommitted)
                    async with s_writer.begin():
                        prof_w = (
                            await s_writer.execute(
                                select(UserProfile)
                                .where(UserProfile.user_id == alice_uid)
                                .with_for_update()
                            )
                        ).scalar_one()
                        prof_w.diet = DietEnum.JAIN
                        await s_writer.execute(
                            delete(UserAllergen).where(UserAllergen.user_id == alice_uid)
                        )
                        s_writer.add(
                            UserAllergen(user_id=alice_uid, allergen_code="gluten")
                        )
                        await s_writer.flush()

                        # Concurrent GET runs in single statement; sees complete pre-commit state
                        sql_count[0] = 0
                        loaded = await get_user_with_profile(s_get, alice_uid)
                        self.assertEqual(sql_count[0], 1)
                        self.assertIsNotNone(loaded)
                        self.assertEqual(loaded.profile.diet, DietEnum.VEG)  # type: ignore[union-attr]
                        self.assertEqual(
                            sorted(ua.allergen_code for ua in loaded.user_allergens),  # type: ignore[union-attr]
                            ["dairy", "peanut", "soy"],
                        )
                        await s_get.rollback()

                    # After writer commits, GET observes complete new state in 1 statement
                    sql_count[0] = 0
                    loaded_after = await get_user_with_profile(s_get, alice_uid)
                    self.assertEqual(sql_count[0], 1)
                    self.assertIsNotNone(loaded_after)
                    self.assertEqual(loaded_after.profile.diet, DietEnum.JAIN)  # type: ignore[union-attr]
                    self.assertEqual(
                        sorted(ua.allergen_code for ua in loaded_after.user_allergens),  # type: ignore[union-attr]
                        ["gluten"],
                    )
            finally:
                event.remove(eng.sync_engine, "before_cursor_execute", _count_sql)
                await eng.dispose()

        asyncio.run(_verify_single_statement_snapshot())

    def test_04_patch_me_individual_multi_allergens_nulls_and_address(self) -> None:
        with TestClient(self.app) as client:
            reg, tok = self._register_and_login(
                client,
                username="patch_user",
                diet="veg",
                allergens=["peanut"],
                city="Bengaluru",
                budget=300,
                address_line="Initial Addr",
                lat=None,
                lng=None,
            )
            uid = reg["user"]["id"]
            hdr = {"Authorization": f"Bearer {tok}"}

            r_diet = client.patch("/api/me", headers=hdr, json={"diet": "jain"})
            self.assertEqual(r_diet.status_code, 200)
            self.assertEqual(r_diet.json()["profile"]["diet"], "jain")
            self.assertEqual(r_diet.json()["profile"]["city"], "Bengaluru")
            self.assertEqual(r_diet.json()["profile"]["allergens"], ["peanut"])
            self.assertEqual(r_diet.json()["profile"]["budget"], 300)

            r_addr = client.patch(
                "/api/me", headers=hdr, json={"address_line": "99 Indiranagar"}
            )
            self.assertEqual(r_addr.status_code, 200)
            self.assertNotIn("address_line", r_addr.json()["profile"])
            self.assertEqual(self._read_db_snapshot(uid)["address_line"], "99 Indiranagar")

            # Empty and whitespace-only strings preserved verbatim (Decision 4 / L-04)
            for str_val in ("   ", ""):
                r_str = client.patch("/api/me", headers=hdr, json={"address_line": str_val})
                self.assertEqual(r_str.status_code, 200)
                self.assertEqual(self._read_db_snapshot(uid)["address_line"], str_val)

            r_multi = client.patch(
                "/api/me",
                headers=hdr,
                json={
                    "city": "Mumbai",
                    "budget": 600,
                    "allergens": ["soy", "dairy", "soy"],
                    "lat": 19.076,
                    "lng": 72.8777,
                },
            )
            self.assertEqual(r_multi.status_code, 200)
            self.assertEqual(
                r_multi.json()["profile"],
                {
                    "diet": "jain",
                    "allergens": ["dairy", "soy"],
                    "city": "Mumbai",
                    "budget": 600,
                    "lat": 19.076,
                    "lng": 72.8777,
                },
            )

            r_clear_alg = client.patch("/api/me", headers=hdr, json={"allergens": []})
            self.assertEqual(r_clear_alg.status_code, 200)
            self.assertEqual(r_clear_alg.json()["profile"]["allergens"], [])
            self.assertEqual(self._read_db_snapshot(uid)["allergens"], [])

            r_nulls = client.patch(
                "/api/me",
                headers=hdr,
                json={"budget": None, "address_line": None, "lat": None, "lng": None},
            )
            self.assertEqual(r_nulls.status_code, 200)
            snap = self._read_db_snapshot(uid)
            self.assertIsNone(snap["budget_max"])
            self.assertIsNone(snap["address_line"])
            self.assertIsNone(snap["lat"])
            self.assertIsNone(snap["lng"])
            self.assertEqual(snap["city"], "Mumbai")
            self.assertEqual(snap["diet"], DietEnum.JAIN)

    def test_05_patch_me_validation_strict_types_bounds_and_immutables(self) -> None:
        with TestClient(self.app) as client:
            alice_reg, alice_tok = self._register_and_login(
                client,
                username="val_alice",
                diet="veg",
                allergens=["peanut"],
                city="Bengaluru",
                budget=350,
                address_line="Alice Addr",
                lat=None,
                lng=None,
            )
            bob_reg, _ = self._register_and_login(
                client, username="val_bob", city="Pune", diet="nonveg", budget=800
            )
            alice_id = alice_reg["user"]["id"]
            bob_id = bob_reg["user"]["id"]
            hdr = {"Authorization": f"Bearer {alice_tok}"}

            r_missing_body = client.patch(
                "/api/me",
                headers={**hdr, "Content-Type": "application/json"},
            )
            self.assertEqual(r_missing_body.status_code, 422)
            self.assertEqual(r_missing_body.json()["error"]["code"], "VALIDATION")

            bad_payloads: list[dict[str, object]] = [
                {"diet": None},
                {"city": None},
                {"allergens": None},
                {"diet": "keto"},
                {"city": "Kolkata"},
                {"allergens": ["sesame"]},
                {"budget": 0},
                {"budget": -100},
                {"budget": 2_147_483_648},
                {"budget": True},
                {"budget": False},
                {"budget": "300"},
                {"budget": 300.0},
                {"budget": 300.5},
                {"address_line": "x" * 256},
                {"address_line": 12345},
                {"address_line": "bad\x00addr"},  # L-04 embedded NUL
                {"address_line": "\x00"},  # L-04 lone NUL
                {"lat": True},
                {"lng": False},
                {"lat": "12.9"},
                {"lng": "77.5"},
                {"lat": -90.1, "lng": 77.5},
                {"lat": 90.1, "lng": 77.5},
                {"lat": 12.9, "lng": -180.1},
                {"lat": 12.9, "lng": 180.1},
                {"lat": 10**400, "lng": 77.5},
                {"lat": -(10**400), "lng": 77.5},
                {"lat": 12.9},
                {"lng": 77.5},
                {"id": bob_id},
                {"user_id": bob_id},
                {"username": "val_bob"},
                {"password": "NewPassword!1"},
                {"password_hash": "$argon2id$fake"},
                {"role": "admin"},
                {"created_at": "2020-01-01T00:00:00Z"},
                {"unknown_field": "abc"},
            ]
            for bad in bad_payloads:
                resp = client.patch("/api/me", headers=hdr, json=bad)
                self.assertEqual(resp.status_code, 422, f"Expected 422 for {bad}: {resp.text}")
                self.assertEqual(resp.json()["error"]["code"], "VALIDATION")

            for raw_json in (
                '{"lat": NaN, "lng": 77.5}',
                '{"lat": Infinity, "lng": 77.5}',
                '{"lat": 12.9, "lng": -Infinity}',
            ):
                resp = client.patch(
                    "/api/me",
                    headers={**hdr, "Content-Type": "application/json"},
                    content=raw_json,
                )
                self.assertEqual(resp.status_code, 422, raw_json)
                self.assertEqual(resp.json()["error"]["code"], "VALIDATION")

            ok_pair = client.patch("/api/me", headers=hdr, json={"lat": 12.97, "lng": 77.59})
            self.assertEqual(ok_pair.status_code, 200)
            for partial_clear in ({"lat": None}, {"lng": None}):
                r_unp = client.patch("/api/me", headers=hdr, json=partial_clear)
                self.assertEqual(r_unp.status_code, 422)
                self.assertEqual(r_unp.json()["error"]["code"], "VALIDATION")

            r_lat_only = client.patch("/api/me", headers=hdr, json={"lat": 13.0})
            self.assertEqual(r_lat_only.status_code, 200)
            self.assertEqual(r_lat_only.json()["profile"]["lat"], 13.0)
            self.assertEqual(r_lat_only.json()["profile"]["lng"], 77.59)

            bob_snap = self._read_db_snapshot(bob_id)
            self.assertEqual(bob_snap["city"], "Pune")
            self.assertEqual(bob_snap["budget_max"], 800)

            alice_snap = self._read_db_snapshot(alice_id)
            self.assertEqual(alice_snap["diet"], DietEnum.VEG)
            self.assertEqual(alice_snap["city"], "Bengaluru")
            self.assertEqual(alice_snap["budget_max"], 350)
            self.assertEqual(alice_snap["address_line"], "Alice Addr")
            self.assertEqual(alice_snap["allergens"], ["peanut"])

            async def _set_soy_present(present: bool) -> None:
                eng = create_async_engine(self.test_url)
                try:
                    async with eng.begin() as conn:
                        if present:
                            await conn.execute(
                                text(
                                    "INSERT INTO allergens (code, label) VALUES ('soy', 'Soy') "
                                    "ON CONFLICT (code) DO NOTHING"
                                )
                            )
                        else:
                            await conn.execute(
                                text("DELETE FROM allergens WHERE code = 'soy'")
                            )
                finally:
                    await eng.dispose()

            asyncio.run(_set_soy_present(False))
            try:
                r_fk = client.patch("/api/me", headers=hdr, json={"allergens": ["soy"]})
                self.assertEqual(r_fk.status_code, 422)
                self.assertEqual(r_fk.json()["error"]["code"], "VALIDATION")
            finally:
                asyncio.run(_set_soy_present(True))
            self.assertEqual(self._read_db_snapshot(alice_id)["allergens"], ["peanut"])

    def test_06_noop_repeated_identical_and_updated_at_semantics(self) -> None:
        with TestClient(self.app) as client:
            reg, tok = self._register_and_login(
                client,
                username="ts_user",
                diet="veg",
                allergens=["peanut"],
                city="Bengaluru",
                budget=350,
                address_line="12 MG Road",
            )
            uid = reg["user"]["id"]
            hdr = {"Authorization": f"Bearer {tok}"}

            old_ts = datetime.now(timezone.utc) - timedelta(hours=1)

            async def _rewind_ts() -> None:
                eng = create_async_engine(self.test_url)
                try:
                    async with eng.begin() as conn:
                        await conn.execute(
                            update(UserProfile)
                            .where(UserProfile.user_id == uid)
                            .values(updated_at=old_ts)
                        )
                finally:
                    await eng.dispose()

            asyncio.run(_rewind_ts())
            snap_before = self._read_db_snapshot(uid)

            r_empty = client.patch("/api/me", headers=hdr, json={})
            self.assertEqual(r_empty.status_code, 200)
            self.assertEqual(self._read_db_snapshot(uid)["updated_at"], snap_before["updated_at"])

            r_same = client.patch(
                "/api/me",
                headers=hdr,
                json={
                    "diet": "veg",
                    "allergens": ["peanut"],
                    "city": "Bengaluru",
                    "budget": 350,
                    "address_line": "12 MG Road",
                    "lat": None,
                    "lng": None,
                },
            )
            self.assertEqual(r_same.status_code, 200)
            self.assertEqual(self._read_db_snapshot(uid)["updated_at"], snap_before["updated_at"])

            r_alg = client.patch(
                "/api/me", headers=hdr, json={"allergens": ["peanut", "soy"]}
            )
            self.assertEqual(r_alg.status_code, 200)
            snap_alg = self._read_db_snapshot(uid)
            self.assertEqual(snap_alg["allergens"], ["peanut", "soy"])
            self.assertGreater(snap_alg["updated_at"], snap_before["updated_at"])

            asyncio.run(_rewind_ts())
            r_scalar = client.patch("/api/me", headers=hdr, json={"budget": 500})
            self.assertEqual(r_scalar.status_code, 200)
            self.assertGreater(
                self._read_db_snapshot(uid)["updated_at"], snap_before["updated_at"]
            )

    def test_07_transaction_ownership_and_complete_rollback(self) -> None:
        with TestClient(self.app) as client:
            reg, _ = self._register_and_login(
                client,
                username="tx_user",
                diet="veg",
                allergens=["peanut"],
                city="Bengaluru",
                budget=350,
                address_line="Orig Addr",
            )
            other_reg, _ = self._register_and_login(
                client,
                username="tx_other",
                diet="nonveg",
                allergens=["dairy"],
                city="Pune",
                budget=800,
                address_line="Other Addr",
                lat=18.52,
                lng=73.85,
            )
            uid_str = reg["user"]["id"]
            other_uid_str = other_reg["user"]["id"]
            uid = UUID(uid_str)

        orig_target = self._read_db_snapshot(uid_str)
        orig_other = self._read_db_snapshot(other_uid_str)

        async def _verify_ownership_and_rollback() -> None:
            eng = create_async_engine(self.test_url)
            sf = async_sessionmaker(eng, class_=AsyncSession, expire_on_commit=False)
            try:
                # L-02: Genuine unrelated pending write in caller session;
                # get_current_user must NOT commit or roll it back.
                async with sf() as s, sf() as s_obs:
                    commit_count = [0]
                    rollback_count = [0]
                    orig_commit = s.commit
                    orig_rollback = s.rollback

                    async def _spy_commit():
                        commit_count[0] += 1
                        return await orig_commit()

                    async def _spy_rollback():
                        rollback_count[0] += 1
                        return await orig_rollback()

                    s.commit = _spy_commit  # type: ignore[method-assign]
                    s.rollback = _spy_rollback  # type: ignore[method-assign]
                    try:
                        s.add(
                            User(
                                username="pending_unrelated_u",
                                password_hash="$argon2id$pending",
                            )
                        )
                        # Execute dependency against same session (autoflush allowed, commit forbidden)
                        u = await get_current_user(user_id=uid, session=s)
                        self.assertEqual(str(u.id), uid_str)
                        self.assertIsNotNone(u.profile)
                        self.assertEqual(commit_count[0], 0)
                        self.assertEqual(rollback_count[0], 0)
                        self.assertTrue(s.in_transaction())

                        # Independent session cannot observe uncommitted row
                        seen = (
                            await s_obs.execute(
                                select(User.username).where(
                                    User.username == "pending_unrelated_u"
                                )
                            )
                        ).scalar_one_or_none()
                        self.assertIsNone(seen)
                    finally:
                        await s.rollback()

                async with sf() as s_chk:
                    after_rb = (
                        await s_chk.execute(
                            select(User.username).where(
                                User.username == "pending_unrelated_u"
                            )
                        )
                    ).scalar_one_or_none()
                    self.assertIsNone(after_rb)

                # L-01: Mid-transaction rollback after real flushed DB writes
                injection_reached = [False]
                async with sf() as s:
                    self.assertFalse(s.in_transaction())
                    orig_flush = s.flush

                    async def _fail_flush(*args, **kwargs):
                        await orig_flush(*args, **kwargs)
                        injection_reached[0] = True
                        raise _InjectedFlushError("Sentinel rollback after real flush")

                    s.flush = _fail_flush  # type: ignore[method-assign]
                    with self.assertRaises(_InjectedFlushError) as ctx:
                        await update_user_profile(
                            s,
                            uid,
                            ProfileUpdateRequest(
                                diet=DietEnum.JAIN,
                                city="Mumbai",
                                budget=999,
                                address_line="Should Rollback",
                                lat=19.07,
                                lng=72.87,
                                allergens=["soy", "gluten"],
                            ),
                        )
                    self.assertTrue(injection_reached[0])
                    self.assertEqual(str(ctx.exception), "Sentinel rollback after real flush")
            finally:
                await eng.dispose()

        asyncio.run(_verify_ownership_and_rollback())

        # Fresh independent session verifies complete original state preserved for both users
        self.assertEqual(self._read_db_snapshot(uid_str), orig_target)
        self.assertEqual(self._read_db_snapshot(other_uid_str), orig_other)

    def test_08_deterministic_concurrency_and_strict_updated_at(self) -> None:
        with TestClient(self.app) as client:
            alice_reg, _ = self._register_and_login(
                client,
                username="conc_alice",
                diet="veg",
                allergens=["peanut"],
                city="Bengaluru",
                budget=300,
                lat=None,
                lng=None,
            )
            bob_reg, _ = self._register_and_login(
                client,
                username="conc_bob",
                diet="nonveg",
                allergens=["dairy"],
                city="Pune",
                budget=700,
                lat=None,
                lng=None,
            )
            alice_id = UUID(alice_reg["user"]["id"])
            bob_id = UUID(bob_reg["user"]["id"])

        async def _run_lock_step(
            eng,
            sf,
            holder_uid: UUID,
            holder_req: ProfileUpdateRequest,
            waiter_uid: UUID,
            waiter_req: ProfileUpdateRequest,
            *,
            bump_holder_future_ts: bool = False,
        ) -> tuple[datetime | None, datetime | None]:
            holder_flushed = asyncio.Event()
            release_holder = asyncio.Event()
            holder_ts: list[datetime | None] = [None]
            waiter_ts: list[datetime | None] = [None]

            async def _holder() -> None:
                async with sf() as s:
                    orig_flush = s.flush

                    async def _pause_flush(*args, **kwargs):
                        await orig_flush(*args, **kwargs)
                        if bump_holder_future_ts:
                            await s.execute(
                                text(
                                    "UPDATE user_profiles "
                                    "SET updated_at = clock_timestamp() + INTERVAL '5 seconds' "
                                    "WHERE user_id = :uid"
                                ),
                                {"uid": holder_uid},
                            )
                        row = (
                            await s.execute(
                                select(UserProfile.updated_at).where(
                                    UserProfile.user_id == holder_uid
                                )
                            )
                        ).scalar_one()
                        holder_ts[0] = row
                        holder_flushed.set()
                        await asyncio.wait_for(release_holder.wait(), timeout=5.0)

                    s.flush = _pause_flush  # type: ignore[method-assign]
                    await update_user_profile(s, holder_uid, holder_req)

            async def _waiter() -> None:
                await asyncio.wait_for(holder_flushed.wait(), timeout=5.0)
                async with sf() as s:
                    out = await update_user_profile(s, waiter_uid, waiter_req)
                    _ = out
                    row = (
                        await s.execute(
                            select(UserProfile.updated_at).where(
                                UserProfile.user_id == waiter_uid
                            )
                        )
                    ).scalar_one()
                    waiter_ts[0] = row

            t_holder = asyncio.create_task(_holder())
            t_waiter = asyncio.create_task(_waiter())
            try:
                await asyncio.wait_for(holder_flushed.wait(), timeout=5.0)
                await _wait_for_db_lock_waiter(eng, timeout_seconds=5.0)
                release_holder.set()
                await asyncio.wait_for(asyncio.gather(t_holder, t_waiter), timeout=10.0)
            finally:
                release_holder.set()
                for t in (t_holder, t_waiter):
                    if not t.done():
                        t.cancel()
                await asyncio.gather(t_holder, t_waiter, return_exceptions=True)

            return holder_ts[0], waiter_ts[0]

        async def _run_all_cases() -> None:
            eng = create_async_engine(self.test_url, pool_size=6)
            sf = async_sessionmaker(eng, class_=AsyncSession, expire_on_commit=False)
            try:
                # A. Independent scalar updates (proven lock contention) preserve both changes
                #    + M-01: future-skewed holder updated_at still strictly surpassed by waiter
                holder_ts, waiter_ts = await _run_lock_step(
                    eng,
                    sf,
                    alice_id,
                    ProfileUpdateRequest(diet=DietEnum.JAIN),
                    alice_id,
                    ProfileUpdateRequest(budget=750),
                    bump_holder_future_ts=True,
                )
                assert holder_ts is not None and waiter_ts is not None
                self.assertGreater(waiter_ts, holder_ts)

                async with sf() as s_chk:
                    ap = (
                        await s_chk.execute(
                            select(UserProfile).where(UserProfile.user_id == alice_id)
                        )
                    ).scalar_one()
                    self.assertEqual(ap.diet, DietEnum.JAIN)
                    self.assertEqual(ap.budget_max, 750)
                    self.assertEqual(ap.updated_at, waiter_ts)

                # B. Concurrent allergen replacements yield exact second complete set
                await _run_lock_step(
                    eng,
                    sf,
                    alice_id,
                    ProfileUpdateRequest(allergens=["dairy", "soy"]),
                    alice_id,
                    ProfileUpdateRequest(allergens=["peanut", "gluten"]),
                )
                async with sf() as s_chk:
                    codes = (
                        await s_chk.execute(
                            select(UserAllergen.allergen_code)
                            .where(UserAllergen.user_id == alice_id)
                            .order_by(UserAllergen.allergen_code)
                        )
                    ).scalars().all()
                    self.assertEqual(list(codes), ["gluten", "peanut"])

                # C. Competing coordinate updates: (12.97, 77.59) holds lock while {"lat": 13.0} waits
                await _run_lock_step(
                    eng,
                    sf,
                    alice_id,
                    ProfileUpdateRequest(lat=12.97, lng=77.59),
                    alice_id,
                    ProfileUpdateRequest(lat=13.0),
                )
                async with sf() as s_chk:
                    ap = (
                        await s_chk.execute(
                            select(UserProfile).where(UserProfile.user_id == alice_id)
                        )
                    ).scalar_one()
                    self.assertIn((ap.lat, ap.lng), ((12.97, 77.59), (13.0, 77.59)))
                    self.assertNotEqual((ap.lat, ap.lng), (None, None))
                    self.assertEqual((ap.lat, ap.lng), (13.0, 77.59))

                # E. Cross-user concurrent isolation (independent overlapping transactions)
                async def _upd_user(uid: UUID, req: ProfileUpdateRequest) -> None:
                    async with sf() as s:
                        await update_user_profile(s, uid, req)

                await asyncio.wait_for(
                    asyncio.gather(
                        _upd_user(alice_id, ProfileUpdateRequest(city="Chennai")),
                        _upd_user(bob_id, ProfileUpdateRequest(city="Delhi", allergens=["egg"])),
                    ),
                    timeout=10.0,
                )
                async with sf() as s_chk:
                    ap = (
                        await s_chk.execute(
                            select(UserProfile).where(UserProfile.user_id == alice_id)
                        )
                    ).scalar_one()
                    bp = (
                        await s_chk.execute(
                            select(UserProfile).where(UserProfile.user_id == bob_id)
                        )
                    ).scalar_one()
                    bob_codes = (
                        await s_chk.execute(
                            select(UserAllergen.allergen_code)
                            .where(UserAllergen.user_id == bob_id)
                            .order_by(UserAllergen.allergen_code)
                        )
                    ).scalars().all()
                    self.assertEqual(ap.city, "Chennai")
                    self.assertEqual(bp.city, "Delhi")
                    self.assertEqual(bp.budget_max, 700)
                    self.assertEqual(list(bob_codes), ["egg"])
            finally:
                await eng.dispose()

        asyncio.run(_run_all_cases())

    def test_09_openapi_nullability_security_and_logging_confidentiality(self) -> None:
        configure_logging("INFO")
        app_logger = logging.getLogger("twiggy_genie")
        log_buf = io.StringIO()
        log_h = logging.StreamHandler(log_buf)
        log_h.setFormatter(app_logger.handlers[0].formatter)
        register_logging_handler(log_h, "twiggy_genie")
        try:
            with TestClient(self.app) as client:
                schema = client.get("/openapi.json").json()
                paths = schema["paths"]
                self.assertEqual(
                    sorted(paths.keys()),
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
                # Exactly 22 operations across 18 paths
                ops = sorted(
                    f"{method.upper()} {path}"
                    for path, item in paths.items()
                    for method in item.keys()
                    if method.lower() in {"get", "post", "patch", "put", "delete"}
                )
                self.assertEqual(
                    ops,
                    [
                        "DELETE /api/cart",
                        "DELETE /api/cart/items/{dish_id}",
                        "GET /api/cart",
                        "GET /api/health",
                        "GET /api/health/db",
                        "GET /api/me",
                        "GET /api/orders",
                        "GET /api/orders/{id}",
                        "GET /api/restaurants",
                        "GET /api/restaurants/{id}",
                        "GET /api/restaurants/{id}/menu",
                        "PATCH /api/cart/items/{dish_id}",
                        "PATCH /api/me",
                        "POST /api/auth/login",
                        "POST /api/auth/register",
                        "POST /api/cart/items",
                        "POST /api/chat",
                        "POST /api/eval/token",
                        "POST /api/orders",
                        "POST /api/orders/confirmations/{confirmation_id}/consent",
                        "POST /api/orders/preview",
                        "POST /api/orders/{id}/cancel",
                    ],
                )

                # L-03: Verify OpenAPI nullability on ProfileUpdateRequest
                patch_schema = schema["components"]["schemas"]["ProfileUpdateRequest"]
                self.assertNotIn("required", patch_schema)
                props = patch_schema["properties"]
                for non_null_field in ("diet", "city", "allergens"):
                    f_schema = props[non_null_field]
                    self.assertNotIn("default", f_schema, non_null_field)
                    self.assertNotEqual(f_schema.get("type"), "null", non_null_field)
                    self.assertFalse(
                        any(sub.get("type") == "null" for sub in f_schema.get("anyOf", [])),
                        f"{non_null_field} must not be nullable in OpenAPI",
                    )
                for nullable_field in ("budget", "address_line", "lat", "lng"):
                    f_schema = props[nullable_field]
                    self.assertTrue(
                        any(sub.get("type") == "null" for sub in f_schema.get("anyOf", [])),
                        f"{nullable_field} must be nullable in OpenAPI",
                    )

                schemes = schema.get("components", {}).get("securitySchemes", {})
                self.assertIn("HTTPBearer", schemes)
                self.assertEqual(schemes["HTTPBearer"]["type"], "http")
                self.assertEqual(schemes["HTTPBearer"]["scheme"], "bearer")
                for method in ("get", "patch"):
                    sec = paths["/api/me"][method].get("security", [])
                    self.assertTrue(any("HTTPBearer" in entry for entry in sec))

                for pub_path, pub_method in (
                    ("/api/health", "get"),
                    ("/api/health/db", "get"),
                    ("/api/auth/register", "post"),
                    ("/api/auth/login", "post"),
                ):
                    self.assertFalse(paths[pub_path][pub_method].get("security"))

                _, tok = self._register_and_login(
                    client, username="log_sec_user", password="LogPassword!987"
                )
                client.get("/api/me", headers={"Authorization": f"Bearer {tok}bad"})
                client.patch(
                    "/api/me",
                    headers={"Authorization": f"Bearer {tok}"},
                    json={"password": "LogPassword!987"},
                )
        finally:
            app_logger.removeHandler(log_h)

        logs = log_buf.getvalue()
        for secret in ("LogPassword!987", "$argon2id$", SYNTHETIC_JWT_SECRET, tok):
            self.assertNotIn(secret, logs)

    def test_10_combined_scalar_and_allergen_deletion_strict_updated_at(self) -> None:
        with TestClient(self.app) as client:
            reg, tok = self._register_and_login(
                client,
                username="m01_autoflush_user",
                diet="veg",
                allergens=["peanut"],
                city="Bengaluru",
                budget=350,
                address_line="12 MG Road",
                lat=None,
                lng=None,
            )
            uid = reg["user"]["id"]
            hdr = {"Authorization": f"Bearer {tok}"}

            async def _set_future_updated_at() -> datetime:
                eng = create_async_engine(self.test_url)
                try:
                    async with eng.begin() as conn:
                        await conn.execute(
                            text(
                                "UPDATE user_profiles "
                                "SET updated_at = clock_timestamp() + INTERVAL '10 seconds' "
                                "WHERE user_id = :uid"
                            ),
                            {"uid": UUID(uid)},
                        )
                    async with eng.connect() as conn:
                        return (
                            await conn.execute(
                                text(
                                    "SELECT clock_timestamp() FROM user_profiles WHERE user_id = :uid"
                                ),
                                {"uid": UUID(uid)},
                            )
                        ).scalar_one()
                finally:
                    await eng.dispose()

            # Case 1: Combined scalar modification + allergen replacement involving deletion
            db_now_1 = asyncio.run(_set_future_updated_at())
            before_1 = self._read_db_snapshot(uid)
            prev_ts_1 = before_1["updated_at"]
            self.assertGreater(prev_ts_1, db_now_1)

            r_replace = client.patch(
                "/api/me",
                headers=hdr,
                json={"budget": 750, "allergens": ["soy"]},
            )
            self.assertEqual(r_replace.status_code, 200, r_replace.text)

            after_1 = self._read_db_snapshot(uid)
            print(
                f"M-01 replace case: prev_ts={prev_ts_1.isoformat()} "
                f"after_ts={after_1['updated_at'].isoformat()}"
            )
            self.assertEqual(after_1["budget_max"], 750)
            self.assertEqual(after_1["allergens"], ["soy"])
            self.assertNotIn("peanut", after_1["allergens"])
            self.assertEqual(len(after_1["allergens"]), 1)
            self.assertEqual(after_1["diet"], before_1["diet"])
            self.assertEqual(after_1["city"], before_1["city"])
            self.assertEqual(after_1["address_line"], before_1["address_line"])
            self.assertEqual(after_1["lat"], before_1["lat"])
            self.assertEqual(after_1["lng"], before_1["lng"])
            self.assertGreater(after_1["updated_at"], prev_ts_1)

            # Case 2: Combined scalar modification + complete allergen removal
            db_now_2 = asyncio.run(_set_future_updated_at())
            before_2 = self._read_db_snapshot(uid)
            prev_ts_2 = before_2["updated_at"]
            self.assertGreater(prev_ts_2, db_now_2)

            r_remove = client.patch(
                "/api/me",
                headers=hdr,
                json={"budget": 800, "allergens": []},
            )
            self.assertEqual(r_remove.status_code, 200, r_remove.text)

            after_2 = self._read_db_snapshot(uid)
            print(
                f"M-01 remove case:  prev_ts={prev_ts_2.isoformat()} "
                f"after_ts={after_2['updated_at'].isoformat()}"
            )
            self.assertEqual(after_2["budget_max"], 800)
            self.assertEqual(after_2["allergens"], [])
            self.assertEqual(after_2["diet"], before_2["diet"])
            self.assertEqual(after_2["city"], before_2["city"])
            self.assertEqual(after_2["address_line"], before_2["address_line"])
            self.assertEqual(after_2["lat"], before_2["lat"])
            self.assertEqual(after_2["lng"], before_2["lng"])
            self.assertGreater(after_2["updated_at"], prev_ts_2)


if __name__ == "__main__":
    unittest.main()
