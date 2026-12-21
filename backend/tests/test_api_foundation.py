import asyncio
import io
import json
import logging
import os
import sys
import time
import unittest
from pathlib import Path
from unittest.mock import patch

import asyncpg
from fastapi import FastAPI
from fastapi.testclient import TestClient
from pydantic import BaseModel, ValidationError
from sqlalchemy import text
from sqlalchemy.exc import OperationalError, ProgrammingError
from sqlalchemy.ext.asyncio import create_async_engine

BACKEND_DIR = Path(__file__).resolve().parents[1]
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

import app.db.session as db_session  # noqa: E402
from app.core.config import Settings, get_settings  # noqa: E402
from app.core.errors import AppError  # noqa: E402
from app.core.logging import configure_logging, redact_sensitive_text  # noqa: E402
from app.db.session import get_db  # noqa: E402
from app.main import create_app  # noqa: E402
from tests.test_db_schema import APPROVED_TEST_DB, validate_test_database_url  # noqa: E402


class _SamplePayload(BaseModel):
    count: int


class _OpaqueObject:
    def __repr__(self) -> str:
        return "<Opaque secret=do_not_leak>"


class TestApiFoundation(unittest.TestCase):
    """M1.3 FastAPI application factory, lifecycle, health, error, logging, and CORS tests."""

    @classmethod
    def setUpClass(cls) -> None:
        cls._prev_database_url = os.environ.get("DATABASE_URL")
        try:
            cls.test_url = validate_test_database_url(os.getenv("TEST_DATABASE_URL"))
            os.environ["DATABASE_URL"] = cls.test_url
            asyncio.run(db_session.reset_db_state_async())
        except Exception:
            cls._restore_env()
            raise

    @classmethod
    def _restore_env(cls) -> None:
        if cls._prev_database_url is None:
            os.environ.pop("DATABASE_URL", None)
        else:
            os.environ["DATABASE_URL"] = cls._prev_database_url
        asyncio.run(db_session.reset_db_state_async())

    @classmethod
    def tearDownClass(cls) -> None:
        cls._restore_env()

    def setUp(self) -> None:
        asyncio.run(db_session.reset_db_state_async())
        self.app: FastAPI = create_app()

    def tearDown(self) -> None:
        self.app.dependency_overrides.clear()
        asyncio.run(db_session.reset_db_state_async())

    def _assert_error_envelope(self, body: dict, expected_code: str) -> dict:
        self.assertIn("error", body)
        err = body["error"]
        self.assertEqual(set(err.keys()), {"code", "message", "details"})
        self.assertEqual(err["code"], expected_code)
        self.assertIsInstance(err["message"], str)
        self.assertIsInstance(err["details"], dict)
        return err

    def test_01_app_factory_lifecycle_and_lazy_db(self) -> None:
        self.assertIsNone(db_session._engine)
        with TestClient(self.app) as client:
            resp = client.get("/api/health")
            self.assertEqual(resp.status_code, 200)
            self.assertEqual(resp.json(), {"status": "ok"})
            self.assertIsNone(db_session._engine)

            db_resp = client.get("/api/health/db")
            self.assertEqual(db_resp.status_code, 200)
            self.assertEqual(db_resp.json(), {"status": "ok"})
            self.assertIsNotNone(db_session._engine)

            # Verify connected DB identity against the configured test target
            async def _check_db_name() -> str:
                eng = create_async_engine(self.test_url)
                try:
                    async with eng.connect() as conn:
                        return str(
                            (await conn.execute(text("SELECT current_database()"))).scalar()
                        )
                finally:
                    await eng.dispose()

            self.assertEqual(asyncio.run(_check_db_name()), APPROVED_TEST_DB)

        # Lifespan shutdown disposes engine
        self.assertIsNone(db_session._engine)
        self.assertIsNone(db_session._session_factory)

    def test_02_repeated_startup_shutdown_lifecycle(self) -> None:
        for _ in range(2):
            app_instance = create_app()
            with TestClient(app_instance) as client:
                self.assertEqual(client.get("/api/health/db").status_code, 200)
            self.assertIsNone(db_session._engine)

    def test_03_health_succeeds_even_when_db_unavailable(self) -> None:
        async def _broken_db():
            raise ConnectionRefusedError("DB down")
            yield  # pragma: no cover

        self.app.dependency_overrides[get_db] = _broken_db
        with TestClient(self.app) as client:
            resp = client.get("/api/health")
            self.assertEqual(resp.status_code, 200)
            self.assertEqual(resp.json(), {"status": "ok"})

    def test_04_health_db_error_classification_vs_programming_error(self) -> None:
        async def _conn_refused():
            raise ConnectionRefusedError("postgresql+asyncpg://u:secret@localhost:5433/db")
            yield  # pragma: no cover

        self.app.dependency_overrides[get_db] = _conn_refused
        with TestClient(self.app, raise_server_exceptions=False) as client:
            r503 = client.get("/api/health/db")
            self.assertEqual(r503.status_code, 503)
            self._assert_error_envelope(r503.json(), "DATABASE_UNAVAILABLE")
            self.assertNotIn("secret", r503.text)

        class _DriverFailSession:
            async def execute(self, *_args, **_kwargs):
                raise asyncpg.PostgresConnectionError("driver secret_pw_1")

        async def _driver_fail_db():
            yield _DriverFailSession()

        self.app.dependency_overrides[get_db] = _driver_fail_db
        with TestClient(self.app, raise_server_exceptions=False) as client:
            r503_drv = client.get("/api/health/db")
            self.assertEqual(r503_drv.status_code, 503)
            self._assert_error_envelope(r503_drv.json(), "DATABASE_UNAVAILABLE")
            self.assertNotIn("secret_pw_1", r503_drv.text)

        class _QueryFailSession:
            async def execute(self, *_args, **_kwargs):
                raise OperationalError(
                    "SELECT 1",
                    {},
                    ConnectionResetError("raw query error with secret_pw_999"),
                )

        async def _query_fail_db():
            yield _QueryFailSession()

        self.app.dependency_overrides[get_db] = _query_fail_db
        with TestClient(self.app, raise_server_exceptions=False) as client:
            r503_sqla = client.get("/api/health/db")
            self.assertEqual(r503_sqla.status_code, 503)
            self._assert_error_envelope(r503_sqla.json(), "DATABASE_UNAVAILABLE")
            self.assertNotIn("secret_pw_999", r503_sqla.text)

        # Non-connectivity OperationalError (e.g. transaction conflict) MUST return 500
        class _TxConflictSession:
            async def execute(self, *_args, **_kwargs):
                raise OperationalError(
                    "SELECT 1", {}, asyncpg.SerializationError("deadlock")
                )

        async def _tx_conflict_db():
            yield _TxConflictSession()

        self.app.dependency_overrides[get_db] = _tx_conflict_db
        with TestClient(self.app, raise_server_exceptions=False) as client:
            r500_tx = client.get("/api/health/db")
            self.assertEqual(r500_tx.status_code, 500)
            self._assert_error_envelope(r500_tx.json(), "INTERNAL_ERROR")

        # SQLAlchemy ProgrammingError MUST return 500 INTERNAL_ERROR, not 503
        class _ProgrammingErrSession:
            async def execute(self, *_args, **_kwargs):
                raise ProgrammingError("SELECT bad", {}, RuntimeError("syntax bug"))

        async def _prog_err_db():
            yield _ProgrammingErrSession()

        self.app.dependency_overrides[get_db] = _prog_err_db
        with TestClient(self.app, raise_server_exceptions=False) as client:
            r500_prog = client.get("/api/health/db")
            self.assertEqual(r500_prog.status_code, 500)
            self._assert_error_envelope(r500_prog.json(), "INTERNAL_ERROR")

        # Unexpected programming error MUST return 500 INTERNAL_ERROR, not 503
        class _BuggySession:
            async def execute(self, *_args, **_kwargs):
                raise ValueError("unexpected programming bug password=bug_secret")

        async def _buggy_db():
            yield _BuggySession()

        self.app.dependency_overrides[get_db] = _buggy_db
        with TestClient(self.app, raise_server_exceptions=False) as client:
            r500 = client.get("/api/health/db")
            self.assertEqual(r500.status_code, 500)
            self._assert_error_envelope(r500.json(), "INTERNAL_ERROR")
            self.assertNotIn("bug_secret", r500.text)

    def test_05_health_db_timeout_bounds_and_cleanup(self) -> None:
        cleaned_up = {"closed": False, "cancelled": False}

        class _SlowSession:
            async def execute(self, *_args, **_kwargs):
                try:
                    await asyncio.sleep(1.0)
                except asyncio.CancelledError:
                    cleaned_up["cancelled"] = True
                    raise

        async def _slow_db():
            try:
                yield _SlowSession()
            finally:
                cleaned_up["closed"] = True

        self.app.dependency_overrides[get_db] = _slow_db
        with patch.object(get_settings(), "db_health_timeout_seconds", 0.05):
            with TestClient(self.app) as client:
                t0 = time.monotonic()
                resp = client.get("/api/health/db")
                elapsed = time.monotonic() - t0
                self.assertEqual(resp.status_code, 503)
                self._assert_error_envelope(resp.json(), "DATABASE_UNAVAILABLE")
                self.assertLess(elapsed, 0.5)
                self.assertTrue(cleaned_up["cancelled"])
                self.assertTrue(cleaned_up["closed"])

    def test_06_error_envelopes_headers_and_detail_serialization(self) -> None:
        @self.app.post("/_test/validate")
        async def _test_validate(payload: _SamplePayload) -> dict[str, int]:
            return {"count": payload.count}

        @self.app.get("/_test/err-401")
        async def _test_401() -> None:
            raise AppError(
                401,
                "UNAUTHENTICATED",
                "Authentication required.",
                headers={"WWW-Authenticate": "Bearer"},
            )

        @self.app.get("/_test/err-403")
        async def _test_403() -> None:
            raise AppError(403, "FORBIDDEN", "Access denied.")

        @self.app.get("/_test/unsafe-details")
        async def _test_unsafe_details() -> None:
            raise AppError(
                400,
                "BAD_REQUEST",
                "Bad input",
                details={
                    "opaque": _OpaqueObject(),
                    "nan_val": float("nan"),
                    "secret_str": "Bearer tok_123",
                },
            )

        @self.app.get("/_test/crash")
        async def _test_crash() -> None:
            raise RuntimeError("boom password=synthetic_secret_123")

        with TestClient(self.app, raise_server_exceptions=False) as client:
            r401 = client.get("/_test/err-401")
            self.assertEqual(r401.status_code, 401)
            self._assert_error_envelope(r401.json(), "UNAUTHENTICATED")
            self.assertEqual(r401.headers.get("www-authenticate"), "Bearer")

            r403 = client.get("/_test/err-403")
            self.assertEqual(r403.status_code, 403)
            self._assert_error_envelope(r403.json(), "FORBIDDEN")

            r404 = client.get("/api/does-not-exist")
            self.assertEqual(r404.status_code, 404)
            self._assert_error_envelope(r404.json(), "NOT_FOUND")

            r405 = client.post("/api/health")
            self.assertEqual(r405.status_code, 405)
            self._assert_error_envelope(r405.json(), "METHOD_NOT_ALLOWED")
            self.assertIn("allow", {k.lower() for k in r405.headers.keys()})

            r422 = client.post("/_test/validate", json={"count": "not_an_int_secret"})
            self.assertEqual(r422.status_code, 422)
            err422 = self._assert_error_envelope(r422.json(), "VALIDATION")
            self.assertIn("errors", err422["details"])
            self.assertNotIn("not_an_int_secret", r422.text)

            r_det = client.get("/_test/unsafe-details")
            self.assertEqual(r_det.status_code, 400)
            det = self._assert_error_envelope(r_det.json(), "BAD_REQUEST")["details"]
            self.assertEqual(det["opaque"], "[NON_SERIALIZABLE]")
            self.assertEqual(det["nan_val"], "[NON_FINITE_FLOAT]")
            self.assertNotIn("tok_123", det["secret_str"])

            r500 = client.get("/_test/crash")
            self.assertEqual(r500.status_code, 500)
            err500 = self._assert_error_envelope(r500.json(), "INTERNAL_ERROR")
            self.assertEqual(err500["details"], {})
            self.assertNotIn("synthetic_secret_123", r500.text)
            self.assertNotIn("Traceback", r500.text)

    def test_07_cors_across_all_status_codes_and_preflight(self) -> None:
        origin = "http://localhost:5173"
        prev_origins = list(get_settings().cors_origins)
        try:
            with patch.object(get_settings(), "cors_origins", [origin]):
                cors_app = create_app()

                @cors_app.post("/_test/validate")
                async def _v(payload: _SamplePayload) -> dict[str, int]:
                    return {"count": payload.count}

                @cors_app.get("/_test/crash")
                async def _c() -> None:
                    raise RuntimeError("crash")

                async def _db_down():
                    raise ConnectionRefusedError("down")
                    yield  # pragma: no cover

                with TestClient(cors_app, raise_server_exceptions=False) as client:
                    # 200
                    r200 = client.get("/api/health", headers={"Origin": origin})
                    self.assertEqual(r200.status_code, 200)
                    self.assertEqual(r200.headers.get("access-control-allow-origin"), origin)

                    # Disallowed origin
                    r_bad = client.get(
                        "/api/health", headers={"Origin": "https://evil.example.com"}
                    )
                    self.assertEqual(r_bad.status_code, 200)
                    self.assertIsNone(r_bad.headers.get("access-control-allow-origin"))

                    # Preflight OPTIONS
                    r_opt = client.options(
                        "/api/health",
                        headers={
                            "Origin": origin,
                            "Access-Control-Request-Method": "GET",
                            "Access-Control-Request-Headers": "Authorization,Content-Type",
                        },
                    )
                    self.assertEqual(r_opt.status_code, 200)
                    self.assertEqual(r_opt.headers.get("access-control-allow-origin"), origin)

                    # 404, 405, 422, 500
                    for method, path, kwargs, expected_status in (
                        ("GET", "/api/missing", {}, 404),
                        ("POST", "/api/health", {}, 405),
                        ("POST", "/_test/validate", {"json": {"count": "bad"}}, 422),
                        ("GET", "/_test/crash", {}, 500),
                    ):
                        resp = client.request(
                            method, path, headers={"Origin": origin}, **kwargs
                        )
                        self.assertEqual(resp.status_code, expected_status)
                        self.assertEqual(
                            resp.headers.get("access-control-allow-origin"), origin
                        )

                    # 503
                    cors_app.dependency_overrides[get_db] = _db_down
                    r503 = client.get("/api/health/db", headers={"Origin": origin})
                    self.assertEqual(r503.status_code, 503)
                    self.assertEqual(r503.headers.get("access-control-allow-origin"), origin)
        finally:
            get_settings().cors_origins = prev_origins

    def test_08_logging_json_redaction_uvicorn_and_sqlalchemy(self) -> None:
        for _ in range(3):
            create_app()
        twiggy_logger = logging.getLogger("twiggy_genie")
        managed_handlers = [
            h
            for h in twiggy_logger.handlers
            if getattr(h, "_twiggy_genie_handler", False)
        ]
        self.assertEqual(len(managed_handlers), 1)

        secrets = (
            "fake_pw_123",
            "eyJhbGciOiJIUzI1NiJ9.abc.xyz",
            "Basic dXNlcjpzZWNyZXQ=",
            "my_synth_jwt_secret",
            "json_secret_val",
        )
        sample = (
            "DB=postgresql+asyncpg://twiggy_user:fake_pw_123@localhost:5433/twiggy_genie "
            "Authorization: Bearer eyJhbGciOiJIUzI1NiJ9.abc.xyz "
            "Auth: Basic dXNlcjpzZWNyZXQ= "
            '{"password": "json_secret_val"} '
            "jwt_secret=my_synth_jwt_secret"
        )
        redacted = redact_sensitive_text(sample)
        for s in ("fake_pw_123", "eyJhbGciOiJIUzI1NiJ9.abc.xyz", "dXNlcjpzZWNyZXQ=", "my_synth_jwt_secret", "json_secret_val"):
            self.assertNotIn(s, redacted)

        # Capture structured JSON log + formatted exception traceback
        stream = io.StringIO()
        handler = managed_handlers[0]
        prev_stream = handler.stream  # type: ignore[attr-defined]
        try:
            handler.stream = stream  # type: ignore[attr-defined]
            configure_logging("INFO").info("Args test: %s", sample)
            try:
                raise RuntimeError(f"boom {sample}")
            except RuntimeError:
                configure_logging("INFO").exception("Failure: %s", "Bearer tok_exc_999")
        finally:
            handler.stream = prev_stream  # type: ignore[attr-defined]

        lines = [ln for ln in stream.getvalue().splitlines() if ln.strip()]
        self.assertEqual(len(lines), 2)
        for line in lines:
            parsed = json.loads(line)
            self.assertIn("timestamp", parsed)
            self.assertIn("level", parsed)
            self.assertIn("message", parsed)
            for s in ("fake_pw_123", "eyJhbGciOiJIUzI1NiJ9.abc.xyz", "dXNlcjpzZWNyZXQ=", "my_synth_jwt_secret", "json_secret_val", "tok_exc_999"):
                self.assertNotIn(s, line)

        # Verify uvicorn.error, uvicorn.access (query string sanitization), and sqlalchemy.engine
        for logger_name, msg, forbidden in (
            ("uvicorn.error", "Error with Bearer uv_tok_111", "uv_tok_111"),
            ("uvicorn.access", '127.0.0.1 - "GET /api/health?token=acc_tok_222 HTTP/1.1" 200', "acc_tok_222"),
            ("sqlalchemy.engine", "url=postgresql+asyncpg://u:sqla_pw_333@localhost:5433/db", "sqla_pw_333"),
        ):
            target_logger = logging.getLogger(logger_name)
            cap = io.StringIO()
            temp_h = logging.StreamHandler(cap)
            prev_level = target_logger.level
            prev_prop = target_logger.propagate
            target_logger.setLevel(logging.INFO)
            target_logger.propagate = False
            target_logger.addHandler(temp_h)
            try:
                # Explicitly invoke logger filters as standard logging does on handle()
                target_logger.info("%s", msg)
            finally:
                target_logger.removeHandler(temp_h)
                target_logger.setLevel(prev_level)
                target_logger.propagate = prev_prop
            self.assertNotIn(forbidden, cap.getvalue())

    def test_09_settings_validation(self) -> None:
        base_kwargs = {"database_url": self.test_url}
        valid = Settings(**base_kwargs)
        self.assertEqual(valid.api_host, "127.0.0.1")
        self.assertEqual(valid.api_port, 8001)
        self.assertEqual(valid.cors_origins, ["http://localhost:5173"])

        for bad_kwargs in (
            {"api_port": 0},
            {"api_port": 65536},
            {"db_health_timeout_seconds": 0},
            {"db_health_timeout_seconds": -1.0},
            {"db_health_timeout_seconds": float("nan")},
            {"db_health_timeout_seconds": float("inf")},
            {"log_level": "TRACE"},
            {"cors_origins": ["*"]},
            {"cors_origins": ["ftp://localhost:5173"]},
            {"cors_origins": []},
            {"api_host": "   "},
            {"app_env": "staging"},
        ):
            with self.assertRaises(ValidationError, msg=f"Should reject {bad_kwargs}"):
                Settings(**base_kwargs, **bad_kwargs)


if __name__ == "__main__":
    unittest.main()
