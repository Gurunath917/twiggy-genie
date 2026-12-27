"""Unit tests for M8.4A production deployment configuration and guards."""

from __future__ import annotations

import os
from pathlib import Path
import ssl
import sys
import tempfile
import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient
from pydantic import ValidationError

REPO_ROOT = Path(__file__).resolve().parents[2]
BACKEND_DIR = REPO_ROOT / "backend"
for p in (str(REPO_ROOT), str(BACKEND_DIR)):
    if p not in sys.path:
        sys.path.insert(0, p)

from app.core.config import Settings, get_settings  # noqa: E402
from app.db.connect import prepare_asyncpg_url_and_connect_args  # noqa: E402
from app.main import create_app  # noqa: E402
from scripts.prod_seed import validate_production_seed_guard  # noqa: E402


class TestDeploymentConfig(unittest.TestCase):
    def test_asyncpg_url_normalization_and_tls_modes(self) -> None:
        # postgres:// + sslmode=require + channel_binding=require
        url, cargs = prepare_asyncpg_url_and_connect_args(
            "postgres://u:p%40ss@db.example.com:5432/prod?sslmode=require&channel_binding=require"
        )
        self.assertTrue(url.startswith("postgresql+asyncpg://"))
        self.assertNotIn("sslmode", url)
        self.assertNotIn("channel_binding", url)
        self.assertIn("ssl", cargs)
        ctx = cargs["ssl"]
        self.assertIsInstance(ctx, ssl.SSLContext)
        self.assertEqual(ctx.verify_mode, ssl.CERT_NONE)
        self.assertFalse(ctx.check_hostname)

        # postgresql:// + explicit verify-full override
        url2, cargs2 = prepare_asyncpg_url_and_connect_args(
            "postgresql://u:pw@db.example.com:5432/prod?sslmode=disable",
            db_ssl_mode="verify-full",
        )
        self.assertTrue(url2.startswith("postgresql+asyncpg://"))
        ctx2 = cargs2["ssl"]
        self.assertEqual(ctx2.verify_mode, ssl.CERT_REQUIRED)
        self.assertTrue(ctx2.check_hostname)

        # verify-ca checks certificate without hostname match
        _, cargs3 = prepare_asyncpg_url_and_connect_args(
            "postgresql+asyncpg://u:pw@db.example.com:5432/prod",
            db_ssl_mode="verify-ca",
        )
        ctx3 = cargs3["ssl"]
        self.assertEqual(ctx3.verify_mode, ssl.CERT_REQUIRED)
        self.assertFalse(ctx3.check_hostname)

        # disable removes ssl connect arg
        _, cargs4 = prepare_asyncpg_url_and_connect_args(
            "postgresql+asyncpg://u:pw@127.0.0.1:5433/twiggy_genie_m12_test?sslmode=disable"
        )
        self.assertEqual(cargs4, {})

        # Reject unsupported sslmode, bad driver, missing root cert without leaking password
        with self.assertRaises(ValueError) as cm:
            prepare_asyncpg_url_and_connect_args(
                "postgres://u:TOPSECRET@db.example.com/prod?sslmode=bogus"
            )
        self.assertNotIn("TOPSECRET", str(cm.exception))
        with self.assertRaises(ValueError):
            prepare_asyncpg_url_and_connect_args("mysql://u:pw@host/db")
        with self.assertRaises(ValueError):
            prepare_asyncpg_url_and_connect_args(
                "postgres://u:pw@db.example.com/prod",
                db_ssl_mode="verify-full",
                db_ssl_root_cert="/nonexistent/ca.pem",
            )

    def test_cors_and_mcp_host_origin_parsing_and_validation(self) -> None:
        base_url = "postgresql+asyncpg://u:pw@localhost:5433/twiggy_genie_m12_test"
        with patch.dict(
            os.environ,
            {
                "DATABASE_URL": base_url,
                "CORS_ORIGINS": "https://app.example.com,https://admin.example.com",
                "MCP_ALLOWED_HOSTS": "app.example.com,app.example.com:*,localhost",
                "MCP_ALLOWED_ORIGINS": "https://mcp.example.com",
                "PORT": "10000",
            },
            clear=False,
        ):
            s = Settings()
            self.assertEqual(s.cors_origins, ["https://app.example.com", "https://admin.example.com"])
            self.assertEqual(s.mcp_allowed_hosts, ["app.example.com", "app.example.com:*", "localhost"])
            self.assertEqual(s.effective_mcp_allowed_origins(), ["https://mcp.example.com"])
            self.assertEqual(s.effective_port(), 10000)

        # Fallback to cors_origins when MCP_ALLOWED_ORIGINS unset
        s_def = Settings(database_url=base_url)
        self.assertEqual(s_def.effective_mcp_allowed_origins(), s_def.cors_origins)

        # JSON array format still supported
        s_json = Settings(
            database_url=base_url,
            cors_origins='["https://a.example.com"]',
            mcp_allowed_hosts='["a.example.com"]',
        )
        self.assertEqual(s_json.cors_origins, ["https://a.example.com"])
        self.assertEqual(s_json.mcp_allowed_hosts, ["a.example.com"])

        for bad in (
            {"mcp_allowed_hosts": ["*"]},
            {"mcp_allowed_hosts": ["https://bad.example.com"]},
            {"mcp_allowed_hosts": ["bad.example.com/path"]},
            {"mcp_allowed_hosts": []},
            {"mcp_allowed_origins": ["*"]},
            {"cors_origins": ["*"]},
            {"port": 0},
            {"port": 70000},
        ):
            with self.assertRaises(ValidationError, msg=f"Should reject {bad}"):
                Settings(database_url=base_url, **bad)

    def test_spa_serving_fallback_and_reserved_route_protection(self) -> None:
        base_url = "postgresql+asyncpg://u:pw@localhost:5433/twiggy_genie_m12_test"
        with tempfile.TemporaryDirectory() as tmp:
            dist = Path(tmp)
            assets = dist / "assets"
            assets.mkdir()
            (dist / "index.html").write_text("<html><body>Twiggy SPA</body></html>", encoding="utf-8")
            (assets / "app-abc123.js").write_text("console.log('ok');", encoding="utf-8")
            secret_file = dist.parent / "secret.txt"
            secret_file.write_text("DO_NOT_SERVE", encoding="utf-8")

            with patch.dict(
                os.environ,
                {"DATABASE_URL": base_url, "FRONTEND_DIST_DIR": str(dist)},
                clear=False,
            ):
                get_settings.cache_clear()
                try:
                    app = create_app()
                    with TestClient(app) as client:
                        # Health still works
                        self.assertEqual(client.get("/api/health").json(), {"status": "ok"})
                        # Root & deep link serve SPA index.html
                        r_root = client.get("/")
                        self.assertEqual(r_root.status_code, 200)
                        self.assertIn("Twiggy SPA", r_root.text)
                        r_deep = client.get("/orders/confirm/12345678-1234-1234-1234-123456789abc")
                        self.assertEqual(r_deep.status_code, 200)
                        self.assertIn("Twiggy SPA", r_deep.text)
                        # Static hashed asset served with immutable cache header
                        r_js = client.get("/assets/app-abc123.js")
                        self.assertEqual(r_js.status_code, 200)
                        self.assertIn("immutable", r_js.headers.get("cache-control", ""))
                        # Missing file-extension asset returns JSON 404, not index.html
                        r_miss_js = client.get("/assets/missing.js")
                        self.assertEqual(r_miss_js.status_code, 404)
                        self.assertEqual(r_miss_js.json()["error"]["code"], "NOT_FOUND")
                        # Reserved /api and /mcp prefixes never return index.html
                        r_api404 = client.get("/api/no-such-route")
                        self.assertEqual(r_api404.status_code, 404)
                        self.assertEqual(r_api404.json()["error"]["code"], "NOT_FOUND")
                        r_mcp404 = client.get("/mcp/extra")
                        self.assertEqual(r_mcp404.status_code, 404)
                        # Path traversal blocked
                        r_trav = client.get("/..%2Fsecret.txt")
                        self.assertEqual(r_trav.status_code, 404)
                        self.assertNotIn("DO_NOT_SERVE", r_trav.text)
                        # Non-GET on SPA route rejected
                        r_post = client.post("/restaurants")
                        self.assertEqual(r_post.status_code, 405)
                finally:
                    get_settings.cache_clear()

        # Explicit invalid FRONTEND_DIST_DIR fails loudly
        with patch.dict(
            os.environ,
            {"DATABASE_URL": base_url, "FRONTEND_DIST_DIR": "/nonexistent/frontend_dist"},
            clear=False,
        ):
            get_settings.cache_clear()
            try:
                with self.assertRaises(RuntimeError):
                    create_app()
            finally:
                get_settings.cache_clear()

    def test_prod_seed_guard_requires_explicit_production_confirmation(self) -> None:
        with self.assertRaises(RuntimeError):
            validate_production_seed_guard(app_env="production", confirm_production=False, dry_run=False)
        with self.assertRaises(RuntimeError):
            validate_production_seed_guard(app_env="development", confirm_production=True, dry_run=False)
        validate_production_seed_guard(app_env="production", confirm_production=True, dry_run=False)
        validate_production_seed_guard(app_env="development", confirm_production=False, dry_run=True)


if __name__ == "__main__":
    unittest.main()
