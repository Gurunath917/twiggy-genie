import asyncio
from contextlib import asynccontextmanager
import json
import os
from pathlib import Path
import sys
import time
import unittest
from unittest.mock import patch
from uuid import uuid4

import httpx
import httpx2
import jwt
from mcp import Client
from mcp.client.streamable_http import streamable_http_client
from mcp.server.mcpserver import Context
from mcp_types import CallToolResult, TextContent
from sqlalchemy import delete, text

BACKEND_DIR = Path(__file__).resolve().parents[1]
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

import app.db.session as db_session  # noqa: E402
from app.core.config import get_settings  # noqa: E402
from app.core.errors import AppError  # noqa: E402
from app.core.security import create_access_token  # noqa: E402
from app.main import create_app  # noqa: E402
from app.mcp.context import run_commerce_tool  # noqa: E402
from app.mcp.server import create_server  # noqa: E402
from app.models import User, UserProfile  # noqa: E402
from tests.test_db_schema import APPROVED_TEST_DB, validate_test_database_url  # noqa: E402

BASE_URL = "http://127.0.0.1:8002"
URL = BASE_URL + "/mcp"
ACCEPT = "application/json, text/event-stream"
VERSION = "2025-11-25"
TOOLS = (
    "search_restaurants", "get_menu", "add_to_cart", "view_cart",
    "preview_order", "place_order", "track_order", "cancel_order",
)
LIST = {"jsonrpc": "2.0", "id": 2, "method": "tools/list"}
READY = {"jsonrpc": "2.0", "method": "notifications/initialized"}


def bearer(token):
    return {"Authorization": f"Bearer {token}"}


def message(response):
    """Read one finite SDK POST response, including its SSE framing."""
    if response.headers["content-type"].startswith("text/event-stream"):
        return next(json.loads(line[6:]) for line in response.iter_lines() if line.startswith("data: {"))
    return response.json()


async def verify_target(session):
    if await session.scalar(text("SELECT current_database()")) != APPROVED_TEST_DB:
        raise RuntimeError("Refusing to run MCP tests outside the disposable database.")


class MCPTestCase(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        test_url = validate_test_database_url(os.getenv("TEST_DATABASE_URL"))
        self.enterContext(patch.dict(os.environ, DATABASE_URL=test_url, JWT_SECRET=uuid4().hex * 2))
        await db_session.reset_db_state_async()
        self.addAsyncCleanup(db_session.reset_db_state_async)
        if get_settings().database_url.get_secret_value() != test_url:
            raise RuntimeError("MCP test session configuration mismatch.")
        self.users = [uuid4(), uuid4()]
        async with db_session.get_session_factory().begin() as session:
            await verify_target(session)
            for uid in self.users:
                session.add(User(
                    id=uid, username=f"mcp_{uid.hex}", password_hash="unused",
                    profile=UserProfile(city="Bengaluru"),
                ))
        self.addAsyncCleanup(self.remove_users)
        self.token, self.other = (create_access_token(uid)[0] for uid in self.users)
        self.app = create_app()

    async def remove_users(self):
        async with db_session.get_session_factory().begin() as session:
            await verify_target(session)
            await session.execute(delete(User).where(User.id.in_(self.users)))

    @asynccontextmanager
    async def running(self, app=None):
        app = app or self.app
        async with asyncio.timeout(20), app.router.lifespan_context(app):
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url=BASE_URL,
                headers={"Accept": ACCEPT}, follow_redirects=False,
            ) as http:
                yield http

    @asynccontextmanager
    async def sdk_client(self, token, mode="auto"):
        async with httpx2.AsyncClient(
            transport=httpx2.ASGITransport(app=self.app), headers=bearer(token),
        ) as http:
            transport = streamable_http_client(URL, http_client=http)
            async with Client(transport, mode=mode, read_timeout_seconds=5) as client:
                yield client

    def signed_token(self, *, algorithm="HS256", omit=None, key=None, **updates):
        settings = get_settings()
        claims = {
            "sub": str(self.users[0]), "iss": settings.jwt_issuer, "aud": settings.jwt_audience,
            "exp": int(time.time()) + 120, **updates,
        }
        if omit:
            del claims[omit]
        return jwt.encode(claims, key or settings.require_jwt_secret(), algorithm=algorithm)

    async def initialize(self, http, version=VERSION):
        response = await http.post("/mcp", headers=bearer(self.token), json={
            "jsonrpc": "2.0", "id": 1, "method": "initialize",
            "params": {
                "protocolVersion": version, "capabilities": {},
                "clientInfo": {"name": "foundation-tests", "version": "1"},
            },
        })
        self.assertEqual(response.status_code, 200)
        self.assertFalse(response.history)
        self.assertTrue(response.headers["content-type"].startswith("text/event-stream"))
        result = message(response)["result"]
        self.assertEqual(result["protocolVersion"], version)
        self.assertEqual(result["serverInfo"]["name"], get_settings().app_name)
        self.assertIn("tools", result["capabilities"])
        sid = response.headers["mcp-session-id"]
        self.assertTrue(sid)
        headers = {**bearer(self.token), "Mcp-Session-Id": sid, "Mcp-Protocol-Version": version}
        self.assertEqual((await http.post("/mcp", headers=headers, json=READY)).status_code, 202)
        return headers

    def assert_unauthenticated(self, response):
        self.assertEqual(response.status_code, 401)
        self.assertEqual(response.headers["www-authenticate"], "Bearer")
        self.assertEqual(response.json()["error"]["code"], "UNAUTHENTICATED")


class TestMCPFoundation(MCPTestCase):
    def assert_inventory(self, response):
        self.assertEqual(response.status_code, 200)
        self.assertCountEqual([t["name"] for t in message(response)["result"]["tools"]], TOOLS)

    async def test_exact_endpoint_handshake_discovery_and_termination(self):
        async with self.running() as http:
            self.assertEqual((await http.post("/mcp/mcp", json=LIST)).status_code, 404)
            for version in ("2025-03-26", "2025-06-18", VERSION):
                headers = await self.initialize(http, version)
                response = await http.post("/mcp", headers=headers, json=LIST)
                self.assert_inventory(response)
                self.assertEqual((await http.delete("/mcp", headers=headers)).status_code, 200)
                self.assertEqual((await http.post("/mcp", headers=headers, json=LIST)).status_code, 404)

    async def test_sdk_client_negotiation_and_production_tools(self):
        async with self.running():
            for mode, version in (("legacy", VERSION), ("auto", "2026-07-28")):
                async with self.sdk_client(self.token, mode) as client:
                    self.assertEqual(client.protocol_version, version)
                    self.assertCountEqual([t.name for t in (await client.list_tools()).tools], TOOLS)

    async def test_lifespan_restart_and_independent_factories(self):
        other_app = create_app()
        self.assertIsNone(self.app.state.mcp.server)
        async with self.running() as http:
            first = self.app.state.mcp.server
            headers = await self.initialize(http)
            async with self.running(other_app) as other_http:
                self.assertIsNot(first, other_app.state.mcp.server)
                self.assertEqual((await other_http.post("/mcp", headers=headers, json=LIST)).status_code, 404)
                other_headers = await self.initialize(other_http)
                self.assert_inventory(await other_http.post("/mcp", headers=other_headers, json=LIST))
            self.assertIsNone(other_app.state.mcp.server)
            self.assertEqual((await http.post("/mcp", headers=headers, json=LIST)).status_code, 200)
        self.assertIsNone(self.app.state.mcp.server)
        self.assertIsNone(db_session._engine)
        async with self.running() as http:
            self.assertIsNot(first, self.app.state.mcp.server)
            self.assertEqual((await http.post("/mcp", headers=headers, json=LIST)).status_code, 404)
            restarted = await self.initialize(http)
            self.assert_inventory(await http.post("/mcp", headers=restarted, json=LIST))

    async def test_missing_invalid_expired_and_nonexistent_user(self):
        invalid = [
            {}, {"Authorization": "Basic invalid"}, bearer("malformed"),
            bearer(self.signed_token(key=uuid4().hex * 2)),
            [("Authorization", f"Bearer {token}") for token in (self.token, self.other)],
            bearer(self.signed_token(exp=int(time.time()) - 30)),
            bearer(self.signed_token(iss="wrong")), bearer(self.signed_token(aud="wrong")),
            bearer(self.signed_token(sub="invalid")), bearer(self.signed_token(algorithm="HS384")),
            bearer(create_access_token(uuid4())[0]),
            *[bearer(self.signed_token(omit=k)) for k in ("iss", "aud", "sub", "exp")],
        ]
        async with self.running() as http:
            for index, headers in enumerate(invalid):
                with self.subTest(case=index):
                    self.assert_unauthenticated(await http.post("/mcp", headers=headers, json=LIST))
            self.assertEqual(db_session.get_engine().pool.checkedout(), 0)

    async def test_reauthentication_ownership_and_replacement_token(self):
        async with self.running() as http:
            headers = await self.initialize(http)
            del headers["Authorization"]
            for method, body in (("POST", LIST), ("POST", READY), ("GET", None), ("DELETE", None)):
                for auth in ({}, bearer("broken"), bearer(self.signed_token(exp=1))):
                    response = await http.request(method, "/mcp", headers={**headers, **auth}, json=body)
                    self.assert_unauthenticated(response)
                response = await http.request(method, "/mcp", headers={**headers, **bearer(self.other)}, json=body)
                self.assertEqual(response.status_code, 403)
                self.assertEqual(response.json()["error"]["code"], "FORBIDDEN")
            renewed = {**headers, **bearer(self.signed_token())}
            response = await http.post("/mcp", headers=renewed, json=LIST)
            self.assert_inventory(response)
            await self.remove_users()
            self.assert_unauthenticated(await http.post("/mcp", headers=renewed, json=LIST))

    async def test_protocol_and_content_negotiation_errors(self):
        async with self.running() as http:
            headers = await self.initialize(http)
            malformed = await http.post("/mcp", content=b"{", headers={**headers, "Content-Type": "application/json"})
            self.assertEqual(malformed.status_code, 400)
            self.assertEqual(malformed.json()["error"]["code"], -32700)
            invalid = await http.post("/mcp", json={"unrecognized": True}, headers=headers)
            self.assertEqual(invalid.json()["error"]["code"], -32600)
            unknown = await http.post("/mcp", json={**LIST, "method": "unknown/method"}, headers=headers)
            self.assertEqual(message(unknown)["error"]["code"], -32601)
            response = await http.post("/mcp", json=LIST, headers={**headers, "Accept": "text/plain"})
            self.assertEqual(response.status_code, 406)
            # 2.4.1's transport security check rejects missing Content-Type before dispatch.
            rejected = await http.post("/mcp", content=b"{}", headers=headers)
            self.assertEqual(rejected.status_code, 400)
            self.assertEqual(rejected.text, "Invalid Content-Type header")
            self.assertEqual((await http.put("/mcp", headers=headers)).status_code, 405)

    async def test_origin_host_and_browser_preflight(self):
        origin = get_settings().cors_origins[0]
        async with self.running() as http:
            headers = await self.initialize(http)
            for extra, status in (({"Origin": "https://bad.invalid"}, 403), ({"Host": "bad.invalid"}, 421)):
                response = await http.post("/mcp", headers={**headers, **extra}, json=LIST)
                self.assertEqual(response.status_code, status)
            response = await http.post("/mcp", headers={**headers, "Origin": origin}, json=LIST)
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.headers["access-control-allow-origin"], origin)
            self.assertIn("mcp-session-id", response.headers["access-control-expose-headers"].lower())
            preflight = await http.options("/mcp", headers={
                "Origin": origin, "Access-Control-Request-Method": "POST",
                "Access-Control-Request-Headers": "authorization,mcp-session-id,mcp-protocol-version",
            })
            self.assertEqual(preflight.status_code, 200)
            rest = await http.get("/api/health", headers={"Origin": origin})
            self.assertNotIn("access-control-expose-headers", rest.headers)
            rest_preflight = await http.options("/api/health", headers={
                "Origin": origin, "Access-Control-Request-Method": "GET",
                "Access-Control-Request-Headers": "mcp-session-id",
            })
            self.assertEqual(rest_preflight.status_code, 400)

    async def test_health_rest_auth_and_openapi_inventory(self):
        async with self.running() as http:
            for path in ("/api/health", "/api/health/db"):
                self.assertEqual((await http.get(path)).json(), {"status": "ok"})
            self.assert_unauthenticated(await http.get("/api/me"))
            self.assertEqual((await http.get("/api/me", headers=bearer(self.token))).status_code, 200)
            paths = (await http.get("/openapi.json")).json()["paths"]
            self.assertEqual(len(paths), 16)
            self.assertTrue(all(path.startswith("/api/") for path in paths))
            operations = [op for item in paths.values() for op in item.values()]
            self.assertEqual(len(operations), 20)
            self.assertEqual(sum(bool(op.get("security")) for op in operations), 16)

    async def test_concurrent_sdk_clients_isolate_identity_and_service_transactions(self):
        server = create_server()
        barrier = asyncio.Barrier(2)
        sessions = []
        requests = []

        @server.tool()
        async def inspect_request(ctx: Context) -> CallToolResult:
            async def operation(user_id, session):
                request = ctx.request_context.request
                requests.append((request.state, "authorization" in request.headers))
                sessions.append(session)
                # A shared session or a transaction left by authentication fails here.
                async with session.begin():
                    await verify_target(session)
                    await barrier.wait()
                    user = await session.get(User, user_id)
                    return CallToolResult(content=[TextContent(type="text", text=str(user.id))])

            return await run_commerce_tool(ctx, operation)

        async def caller(token, mode):
            async with self.sdk_client(token, mode) as client:
                result = await client.call_tool("inspect_request", {})
                self.assertFalse(result.is_error)
                return result.content[0].text

        with patch("app.mcp.server.create_server", return_value=server):
            async with self.running() as http:
                for mode in ("legacy", "auto"):
                    actual = await asyncio.gather(caller(self.token, mode), caller(self.other, mode))
                    self.assertEqual(actual, [str(uid) for uid in self.users])
                self.assertEqual(len(set(sessions)), 4)
                self.assertTrue(all(not s.in_transaction() for s in sessions))
                self.assertEqual(len({id(state) for state, _ in requests}), 4)
                self.assertFalse(any(has_auth for _, has_auth in requests))
                self.assertFalse(hasattr(self.app.state, "mcp_user_id"))
                self.assert_unauthenticated(await http.post("/mcp", json=LIST))
                self.assertEqual(db_session.get_engine().pool.checkedout(), 0)

    async def test_tool_errors_are_structured_and_internal_details_are_private(self):
        server = create_server()
        private = "SELECT private_test_marker"

        @server.tool()
        async def fail(ctx: Context, expected: bool) -> CallToolResult:
            async def operation(user_id, session):
                await verify_target(session)
                if expected:
                    raise AppError(422, "VALIDATION", "Invalid selection.", {"field": "item"})
                raise RuntimeError(private)

            return await run_commerce_tool(ctx, operation)

        with patch("app.mcp.server.create_server", return_value=server):
            async with self.running(), self.sdk_client(self.token) as client:
                with self.assertLogs("twiggy_genie.mcp", level="ERROR") as logs:
                    for expected, code in ((True, "VALIDATION"), (False, "INTERNAL_ERROR")):
                        result = await client.call_tool("fail", {"expected": expected})
                        self.assertTrue(result.is_error)
                        payload = json.loads(result.content[0].text)
                        self.assertEqual(payload, result.structured_content)
                        self.assertEqual(payload["error"]["code"], code)
                        self.assertNotIn(private, str(result))
                        self.assertNotIn("Traceback", str(result))
                        self.assertEqual(db_session.get_engine().pool.checkedout(), 0)
                self.assertNotIn(private, str(logs.output))

    async def test_auth_failure_and_cancellation_release_database_connections(self):
        started = asyncio.Event()

        async def block(user_id, session):
            await verify_target(session)
            started.set()
            await asyncio.Event().wait()

        async with self.running() as http:
            with patch("app.mcp.server.get_current_user", side_effect=block):
                task = asyncio.create_task(http.post("/mcp", headers=bearer(self.token), json=LIST))
                try:
                    await asyncio.wait_for(started.wait(), 5)
                finally:
                    task.cancel()
                    await asyncio.gather(task, return_exceptions=True)
                self.assertTrue(task.cancelled())
            self.assertEqual(db_session.get_engine().pool.checkedout(), 0)
            private = "SELECT private_test_marker"
            with (
                patch("app.mcp.server.get_current_user", side_effect=RuntimeError(private)),
                self.assertLogs("twiggy_genie.mcp", level="ERROR") as logs,
            ):
                response = await http.post("/mcp", headers=bearer(self.token), json=LIST)
            self.assertEqual(response.status_code, 500)
            self.assertEqual(response.json()["error"]["code"], "INTERNAL_ERROR")
            for raw in (self.token, private, "Traceback", "Authorization"):
                self.assertFalse(raw in response.text or raw in str(logs.output))
            self.assertEqual(db_session.get_engine().pool.checkedout(), 0)
