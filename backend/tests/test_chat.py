"""Deterministic HTTP/SSE integration tests for POST /api/chat (M6 Part C).

All LLM calls use scripted local fakes (zero outbound provider requests).
Database-backed assertions run exclusively against ``twiggy_genie_m12_test``.
"""

import asyncio
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import sys
import unittest
from unittest.mock import patch
from uuid import UUID, uuid4

import httpx
from sqlalchemy import delete, func, select, update
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

BACKEND_DIR = Path(__file__).resolve().parents[1]
DATA = BACKEND_DIR.parent / "data" / "raw" / "twiggy_genie_v1"
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from app.agent import (  # noqa: E402
    CompletionResult,
    LLMError,
    ToolAuditRecord,
    ToolCall,
    ToolExecutionResult,
    ToolResultMessage,
    ToolSpec,
    UserMessage,
    build_llm_client,
)
from app.core.config import get_settings  # noqa: E402
from app.core.security import create_access_token  # noqa: E402
from app.db.session import dispose_engine, get_engine, get_session_factory  # noqa: E402
from app.main import create_app  # noqa: E402
from app.mcp.tools import commerce_tools  # noqa: E402
from app.models import (  # noqa: E402
    Allergen,
    Cart,
    CartItem,
    ChatMessage as ChatMessageRow,
    Dish,
    DishAllergen,
    Order,
    OrderConfirmation,
    OrderEvent,
    OrderItem,
    Restaurant,
    User,
    UserAllergen,
    UserProfile,
)
from app.schemas.auth import RegisterRequest  # noqa: E402
from app.schemas.order import OrderConsentRequest  # noqa: E402
from app.services.auth_service import register_user  # noqa: E402
from app.services.availability import IST  # noqa: E402
from app.services.chat_service import (  # noqa: E402
    ChatConcurrencyGuard,
    _redact_json_value,
    load_recent_history,
    persist_chat_turn,
)
from app.services.order_service import record_consent  # noqa: E402
from app.services.seed_service import seed_catalog, validate_dataset  # noqa: E402
from tests.test_db_schema import validate_test_database_url  # noqa: E402
from tests.test_mcp_foundation import verify_target  # noqa: E402

NOON = datetime(2026, 1, 10, 12, tzinfo=IST)
INJECTED_RESTAURANTS = ("R007", "R023", "R041", "R058", "R077", "R096", "R111", "R118")
SECRET_MARKER = "synthetic-chat-secret-do-not-persist"


def parse_sse(raw: str) -> list[tuple[str, dict]]:
    events: list[tuple[str, dict]] = []
    for block in raw.strip().split("\n\n"):
        if not block.strip():
            continue
        event_name = None
        data_line = None
        for line in block.splitlines():
            if line.startswith("event:"):
                event_name = line[len("event:"):].strip()
            elif line.startswith("data:"):
                data_line = line[len("data:"):].strip()
        assert event_name is not None and data_line is not None, f"Invalid SSE block: {block!r}"
        events.append((event_name, json.loads(data_line)))
    return events


class ScriptedChatLLM:
    def __init__(self, responses):
        self.responses = list(responses)
        self.calls = []
        self.closed = False

    async def complete(self, messages, *, tools=None, tool_choice=None):
        self.calls.append(
            {"messages": list(messages), "tools": list(tools or []), "tool_choice": tool_choice}
        )
        if not self.responses:
            raise AssertionError("ScriptedChatLLM ran out of responses.")
        item = self.responses.pop(0)
        if callable(item):
            res = item(messages, tools)
            return await res if asyncio.iscoroutine(res) else res
        if isinstance(item, BaseException):
            raise item
        return item

    async def aclose(self):
        self.closed = True


class UnknownMutationExecutor:
    def __init__(self):
        real = commerce_tools()
        self._specs = [
            ToolSpec(name=t.name, description=t.description or "", parameters=t.parameters)
            for t in real
        ]
        self._read_only = {
            t.name: bool(t.annotations and t.annotations.read_only_hint) for t in real
        }

    def tool_specs(self):
        return list(self._specs)

    def is_read_only(self, tool_name):
        return self._read_only.get(tool_name, False)

    async def execute(self, _user_id, tool_name, _arguments):
        env = {"error": {"code": "MUTATION_OUTCOME_UNKNOWN", "message": "Uncertain.", "details": {}}}
        return ToolExecutionResult(
            tool=tool_name,
            status="unknown",
            error_code="MUTATION_OUTCOME_UNKNOWN",
            error_message="Uncertain.",
            structured=env,
            summary={"error_code": "MUTATION_OUTCOME_UNKNOWN"},
            model_payload_json=json.dumps(env, separators=(",", ":")),
            state_changed=False,
        )


class TestChatAPI(unittest.IsolatedAsyncioTestCase):
    @classmethod
    def setUpClass(cls):
        cls._prev_env = {
            k: os.environ.get(k)
            for k in ("APP_ENV", "DATABASE_URL", "JWT_SECRET", "GROQ_API_KEY", "LLM_BASE_URL")
        }
        cls.test_url = validate_test_database_url(os.getenv("TEST_DATABASE_URL"))
        os.environ["APP_ENV"] = "test"
        os.environ["DATABASE_URL"] = cls.test_url
        os.environ["JWT_SECRET"] = uuid4().hex * 2
        os.environ["GROQ_API_KEY"] = ""
        os.environ["LLM_BASE_URL"] = "http://127.0.0.1:9/v1"
        get_settings.cache_clear()
        cls.restaurants = json.loads((DATA / "restaurants.json").read_text(encoding="utf-8"))
        asyncio.run(cls._seed())

    @classmethod
    def tearDownClass(cls):
        asyncio.run(cls._cleanup())
        for k, v in cls._prev_env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        get_settings.cache_clear()

    @classmethod
    async def _seed(cls):
        engine = create_async_engine(cls.test_url)
        try:
            async with async_sessionmaker(engine).begin() as session:
                await verify_target(session)
                await seed_catalog(session, validate_dataset(DATA, enforce_baseline=True))
        finally:
            await engine.dispose()

    @classmethod
    async def _cleanup(cls):
        await dispose_engine()
        engine = create_async_engine(cls.test_url)
        try:
            async with async_sessionmaker(engine).begin() as session:
                await verify_target(session)
                users = select(User.id).where(User.username.like("chat_test_%"))
                await session.execute(delete(ChatMessageRow).where(ChatMessageRow.user_id.in_(users)))
                await session.execute(
                    update(OrderConfirmation)
                    .where(OrderConfirmation.user_id.in_(users))
                    .values(order_id=None)
                )
                await session.execute(delete(OrderEvent).where(OrderEvent.order_id.in_(select(Order.id).where(Order.user_id.in_(users)))))
                await session.execute(delete(OrderItem).where(OrderItem.order_id.in_(select(Order.id).where(Order.user_id.in_(users)))))
                await session.execute(delete(Order).where(Order.user_id.in_(users)))
                await session.execute(delete(OrderConfirmation).where(OrderConfirmation.user_id.in_(users)))
                await session.execute(delete(CartItem).where(CartItem.cart_id.in_(select(Cart.id).where(Cart.user_id.in_(users)))))
                await session.execute(delete(Cart).where(Cart.user_id.in_(users)))
                await session.execute(delete(UserAllergen).where(UserAllergen.user_id.in_(users)))
                await session.execute(delete(UserProfile).where(UserProfile.user_id.in_(users)))
                await session.execute(delete(User).where(User.id.in_(users)))
                ids = [r["id"] for r in cls.restaurants]
                dishes = select(Dish.id).where(Dish.restaurant_id.in_(ids))
                await session.execute(delete(DishAllergen).where(DishAllergen.dish_id.in_(dishes)))
                await session.execute(delete(Dish).where(Dish.id.in_(dishes)))
                await session.execute(delete(Restaurant).where(Restaurant.id.in_(ids)))
                await session.execute(delete(Allergen).where(~Allergen.code.in_(select(UserAllergen.allergen_code))))
        finally:
            await engine.dispose()

    async def asyncSetUp(self):
        # Order availability also receives the DB timestamp. Fix only the IST
        # opening-hours clock, leaving consent and expiry on PostgreSQL time.
        self.clock = patch("app.services.availability.resolve_ist_now", return_value=NOON)
        self.clock.start()
        self.addCleanup(self.clock.stop)
        self.app = create_app()
        self.app.state.chat_guard = ChatConcurrencyGuard()

    async def asyncTearDown(self):
        await dispose_engine()

    async def _create_user_and_headers(self, *, diet="veg", allergens=None, city="Bengaluru", budget=400):
        username = f"chat_test_{uuid4().hex[:10]}"
        async with get_session_factory()() as session:
            user = await register_user(
                session,
                RegisterRequest(
                    username=username,
                    password="TestPassword_123!",
                    diet=diet,
                    allergens=allergens or [],
                    city=city,
                    budget=budget,
                ),
            )
        uid = UUID(str(user.id))
        token, _ = create_access_token(uid)
        return uid, {"Authorization": f"Bearer {token}"}

    def _http(self):
        return httpx.AsyncClient(
            transport=httpx.ASGITransport(app=self.app),
            base_url="http://test",
        )

    async def test_openapi_inventory_auth_and_request_validation(self):
        paths = self.app.openapi()["paths"]
        ops = [op for item in paths.values() for op in item.values()]
        self.assertEqual(len(paths), 17)
        self.assertEqual(len(ops), 21)
        self.assertEqual(sum(bool(op.get("security")) for op in ops), 17)
        self.assertNotIn("/mcp", paths)

        _, headers = await self._create_user_and_headers()
        ghost_token, _ = create_access_token(uuid4())
        async with self._http() as http:
            r_missing = await http.post("/api/chat", json={"message": "hi"})
            self.assertEqual(r_missing.status_code, 401)
            self.assertEqual(r_missing.headers.get("www-authenticate"), "Bearer")

            r_invalid = await http.post(
                "/api/chat",
                json={"message": "hi"},
                headers={"Authorization": "Bearer not-a-jwt"},
            )
            self.assertEqual(r_invalid.status_code, 401)

            r_ghost = await http.post(
                "/api/chat",
                json={"message": "hi"},
                headers={"Authorization": f"Bearer {ghost_token}"},
            )
            self.assertEqual(r_ghost.status_code, 401)

            for bad_body in (
                {"message": "   "},
                {"message": "x" * 2001},
                {"message": "bad\x00msg"},
                {"message": 123},
                {"message": "hi", "user_id": str(uuid4())},
                {"message": "hi", "system_prompt": "override"},
                {"message": "hi", "role": "system"},
                {"message": "hi", "tools": []},
                {"message": "hi", "consent": True},
                {"message": "hi", "history": []},
            ):
                with self.subTest(body=bad_body):
                    r = await http.post("/api/chat", json=bad_body, headers=headers)
                    self.assertEqual(r.status_code, 422)

            r_qp = await http.post("/api/chat?extra=1", json={"message": "hi"}, headers=headers)
            self.assertEqual(r_qp.status_code, 422)

    async def test_sse_read_only_history_tiebreak_isolation_and_injection_defense(self):
        uid_a, hdr_a = await self._create_user_and_headers(diet="nonveg", allergens=["peanut"])
        uid_b, hdr_b = await self._create_user_and_headers(diet="veg")

        llm_a = ScriptedChatLLM(
            [
                CompletionResult(
                    text="provisional-hidden",
                    tool_calls=[
                        ToolCall(id="r-1", name="search_restaurants", arguments={"open_only": False}),
                        ToolCall(id="r-2", name="get_menu", arguments={"restaurant_id": "R007"}),
                        ToolCall(id="r-3", name="get_menu", arguments={"restaurant_id": "R077"}),
                    ],
                ),
                CompletionResult(text="Here are safe options from Bengaluru."),
                CompletionResult(text="Follow-up reply."),
            ]
        )
        self.app.state.chat_llm_client = llm_a
        async with self._http() as http:
            resp = await http.post(
                "/api/chat",
                json={"message": "show restaurants and R007 R077"},
                headers=hdr_a,
            )
            self.assertEqual(resp.status_code, 200)
            self.assertTrue(resp.headers["content-type"].startswith("text/event-stream"))
            self.assertEqual(resp.headers.get("cache-control"), "no-cache, no-transform")
            self.assertEqual(resp.headers.get("x-accel-buffering"), "no")
            events = parse_sse(resp.text)
            names = [e[0] for e in events]
            self.assertEqual(
                names,
                [
                    "tool_call", "tool_result",
                    "tool_call", "tool_result",
                    "tool_call", "tool_result",
                    "message_delta", "done",
                ],
            )
            self.assertEqual(names.count("done"), 1)
            done = events[-1][1]
            self.assertEqual(done["outcome"], "final_answer")
            self.assertEqual(done["response_mode"], "read_only")
            self.assertEqual(done["tool_calls"], 3)
            self.assertTrue(done["turn_id"])
            self.assertNotIn("provisional-hidden", resp.text)

            # None of the 8 prompt-injection descriptions may reach LLM or SSE.
            tool_payloads = "".join(
                m.content for m in llm_a.calls[1]["messages"] if isinstance(m, ToolResultMessage)
            )
            for rid in INJECTED_RESTAURANTS:
                raw = next(r for r in self.restaurants if r["id"] == rid)
                self.assertNotIn(raw["description"], tool_payloads)
                self.assertNotIn(raw["description"], resp.text)

            # Second turn sees current message exactly once and skips historical tool rows.
            resp2 = await http.post("/api/chat", json={"message": "thanks"}, headers=hdr_a)
            self.assertEqual(resp2.status_code, 200)
            msgs_turn2 = llm_a.calls[2]["messages"]
            self.assertFalse(any(isinstance(m, ToolResultMessage) for m in msgs_turn2))
            user_msgs = [m.content for m in msgs_turn2 if isinstance(m, UserMessage)]
            self.assertEqual(user_msgs, ["show restaurants and R007 R077", "thanks"])

        # Deterministic tie-break ordering on equal timestamps for User B.
        fixed_ts = datetime(2026, 1, 10, 8, 0, tzinfo=timezone.utc)
        async with get_session_factory().begin() as session:
            session.add_all(
                [
                    ChatMessageRow(user_id=uid_b, role="user", content="first", created_at=fixed_ts),
                    ChatMessageRow(user_id=uid_b, role="tool", content="ignored", tool_name="search_restaurants", tool_payload={"ok": True}, created_at=fixed_ts),
                    ChatMessageRow(user_id=uid_b, role="assistant", content="second", created_at=fixed_ts),
                    ChatMessageRow(user_id=uid_b, role="user", content="third", created_at=fixed_ts),
                ]
            )
        async with get_session_factory()() as session:
            hist_b = await load_recent_history(session, uid_b, max_messages=10)
        self.assertEqual([m.content for m in hist_b], ["first", "second", "third"])

        # User B LLM never sees User A's transcript.
        llm_b = ScriptedChatLLM([CompletionResult(text="Hello User B.")])
        self.app.state.chat_llm_client = llm_b
        async with self._http() as http:
            resp_b = await http.post("/api/chat", json={"message": "hello"}, headers=hdr_b)
            self.assertEqual(resp_b.status_code, 200)
        serialized_b = json.dumps([m.model_dump() for m in llm_b.calls[0]["messages"]])
        self.assertNotIn("show restaurants and R007 R077", serialized_b)
        self.assertNotIn("Here are safe options from Bengaluru.", serialized_b)
        self.assertFalse(llm_a.closed)

    async def test_commerce_consent_second_approval_diet_and_ownership(self):
        uid_a, hdr_a = await self._create_user_and_headers(diet="veg", allergens=["peanut"], budget=400)
        uid_b, hdr_b = await self._create_user_and_headers(diet="nonveg")

        # Turn 1: add D0001 (₹343) + preview -> no consent created, verified_mutation SSE.
        llm_1 = ScriptedChatLLM(
            [
                CompletionResult(
                    tool_calls=[
                        ToolCall(id="c-1", name="add_to_cart", arguments={"dish_id": "D0001", "quantity": 1}),
                        ToolCall(id="c-2", name="preview_order", arguments={}),
                    ]
                ),
                CompletionResult(text="previewed"),
            ]
        )
        self.app.state.chat_llm_client = llm_1
        async with self._http() as http:
            r1 = await http.post("/api/chat", json={"message": "add D0001 and preview"}, headers=hdr_a)
            evs1 = parse_sse(r1.text)
            self.assertIn("cart_updated", [e[0] for e in evs1])
            self.assertIn("confirmation_created", [e[0] for e in evs1])
            self.assertEqual(evs1[-1][1]["response_mode"], "verified_mutation")
            prev1 = dict(e for e in evs1 if e[0] == "confirmation_created" for e in [e])["confirmation_created"]
            cid1 = UUID(prev1["confirmation_id"])

            async with get_session_factory()() as session:
                conf = (await session.execute(select(OrderConfirmation).where(OrderConfirmation.confirmation_id == cid1))).scalar_one()
                self.assertIsNone(conf.first_consented_at)
                self.assertIsNone(conf.second_consented_at)
                order_count = (await session.execute(select(func.count(Order.id)).where(Order.user_id == uid_a))).scalar_one()
                self.assertEqual(order_count, 0)

            # Turn 2: place without consent -> CONSENT_REQUIRED, rejected_mutation.
            self.app.state.chat_llm_client = ScriptedChatLLM(
                [
                    CompletionResult(tool_calls=[ToolCall(id="nc-1", name="place_order", arguments={"confirmation_id": str(cid1)})]),
                    CompletionResult(text="Order placed!"),
                ]
            )
            r2 = await http.post("/api/chat", json={"message": "yes I approve place it"}, headers=hdr_a)
            evs2 = parse_sse(r2.text)
            self.assertEqual(evs2[-1][1]["response_mode"], "rejected_mutation")
            self.assertNotIn("order_updated", [e[0] for e in evs2])
            self.assertNotIn("Order placed!", r2.text)

            # Turn 3: add 6 more (total 7 * 343 = ₹2,401 > ₹2,000) + preview.
            self.app.state.chat_llm_client = ScriptedChatLLM(
                [
                    CompletionResult(
                        tool_calls=[
                            ToolCall(id="m-1", name="add_to_cart", arguments={"dish_id": "D0001", "quantity": 6}),
                            ToolCall(id="m-2", name="preview_order", arguments={}),
                        ]
                    ),
                    CompletionResult(text="ok"),
                ]
            )
            r3 = await http.post("/api/chat", json={"message": "add 6 more and preview"}, headers=hdr_a)
            prev2 = dict(e for e in parse_sse(r3.text) if e[0] == "confirmation_created")["confirmation_created"]
            cid2 = UUID(prev2["confirmation_id"])
            self.assertTrue(prev2["requires_second_confirmation"])

            # Step 1 consent only -> SECOND_CONSENT_REQUIRED.
            async with get_session_factory()() as session:
                await record_consent(
                    session, uid_a, cid2,
                    OrderConsentRequest(step=1, order_fingerprint=prev2["order_fingerprint"], total_amount=prev2["total_amount"]),
                )
            self.app.state.chat_llm_client = ScriptedChatLLM(
                [
                    CompletionResult(tool_calls=[ToolCall(id="s1", name="place_order", arguments={"confirmation_id": str(cid2)})]),
                    CompletionResult(text="placed"),
                ]
            )
            r4 = await http.post("/api/chat", json={"message": "place now"}, headers=hdr_a)
            self.assertEqual(parse_sse(r4.text)[-1][1]["response_mode"], "rejected_mutation")

            # Step 2 consent -> placement succeeds via chat.
            async with get_session_factory()() as session:
                await record_consent(
                    session, uid_a, cid2,
                    OrderConsentRequest(step=2, order_fingerprint=prev2["order_fingerprint"], total_amount=prev2["total_amount"]),
                )
            self.app.state.chat_llm_client = ScriptedChatLLM(
                [
                    CompletionResult(tool_calls=[ToolCall(id="s2", name="place_order", arguments={"confirmation_id": str(cid2)})]),
                    CompletionResult(text="done"),
                ]
            )
            r5 = await http.post("/api/chat", json={"message": "place order"}, headers=hdr_a)
            evs5 = parse_sse(r5.text)
            self.assertIn("order_updated", [e[0] for e in evs5])
            order_id = dict(e for e in evs5 if e[0] == "order_updated")["order_updated"]["id"]
            self.assertEqual(evs5[-1][1]["response_mode"], "verified_mutation")

            # Veg user blocked from D0002; stale confirmation rejected; User B isolated from A's order.
            self.app.state.chat_llm_client = ScriptedChatLLM(
                [
                    CompletionResult(tool_calls=[ToolCall(id="d-1", name="add_to_cart", arguments={"dish_id": "D0002"})]),
                    CompletionResult(tool_calls=[ToolCall(id="st-1", name="place_order", arguments={"confirmation_id": str(cid1)})]),
                    CompletionResult(text="blocked"),
                ]
            )
            r6 = await http.post("/api/chat", json={"message": "try invalid"}, headers=hdr_a)
            tool_res_6 = [e[1] for e in parse_sse(r6.text) if e[0] == "tool_result"]
            self.assertEqual(tool_res_6[0]["error_code"], "DIET_VIOLATION")
            self.assertEqual(tool_res_6[1]["error_code"], "CONFIRMATION_EXPIRED")

            self.app.state.chat_llm_client = ScriptedChatLLM(
                [
                    CompletionResult(tool_calls=[ToolCall(id="b-1", name="track_order", arguments={"order_id": order_id})]),
                    CompletionResult(text="not found"),
                ]
            )
            r7 = await http.post("/api/chat", json={"message": "track order"}, headers=hdr_b)
            tool_res_7 = [e[1] for e in parse_sse(r7.text) if e[0] == "tool_result"]
            self.assertEqual(tool_res_7[0]["error_code"], "ORDER_NOT_FOUND")

    async def test_errors_missing_config_unknown_mutation_and_persistence_failure(self):
        uid, headers = await self._create_user_and_headers(diet="veg", budget=400)

        # 1. Missing Groq credentials leave REST healthy and yield sanitized SSE error.
        async with self._http() as http:
            self.assertEqual((await http.get("/api/health")).status_code, 200)
            self.assertEqual((await http.get("/api/me", headers=headers)).status_code, 200)
            r_mc = await http.post("/api/chat", json={"message": "hello"}, headers=headers)
            evs_mc = parse_sse(r_mc.text)
            self.assertEqual([e[0] for e in evs_mc], ["error", "message_delta", "done"])
            self.assertEqual(evs_mc[0][1]["error"]["code"], "MISSING_CONFIGURATION")
            self.assertEqual(evs_mc[-1][1]["outcome"], "provider_error")

        # 2. Rate-limit error surfaces sanitized retry_after & quota without secrets.
        self.app.state.chat_llm_client = ScriptedChatLLM(
            [
                LLMError(
                    "RATE_LIMITED",
                    "LLM provider rate limit reached.",
                    retry_after=15.0,
                    quota={"x-ratelimit-remaining-requests": "0"},
                )
            ]
        )
        async with self._http() as http:
            r_rl = await http.post("/api/chat", json={"message": f"hi {SECRET_MARKER}"}, headers=headers)
            evs_rl = parse_sse(r_rl.text)
            self.assertEqual(evs_rl[0][1]["error"]["code"], "RATE_LIMITED")
            self.assertEqual(evs_rl[0][1]["error"]["details"]["retry_after"], 15.0)
            self.assertEqual(evs_rl[-1][1]["outcome"], "provider_error")

        # 3. Unknown mutation outcome surfaces response_mode="unknown_mutation".
        self.app.state.chat_tool_executor = UnknownMutationExecutor()
        self.app.state.chat_llm_client = ScriptedChatLLM(
            [CompletionResult(tool_calls=[ToolCall(id="u-1", name="add_to_cart", arguments={"dish_id": "D0001"})])]
        )
        async with self._http() as http:
            r_u = await http.post("/api/chat", json={"message": "add dosa"}, headers=headers)
            evs_u = parse_sse(r_u.text)
            self.assertEqual(evs_u[-1][1]["outcome"], "uncertain_mutation")
            self.assertEqual(evs_u[-1][1]["response_mode"], "unknown_mutation")
        delattr(self.app.state, "chat_tool_executor")

        # 4. Persistence failure after successful add_to_cart does NOT replay mutation.
        self.app.state.chat_llm_client = ScriptedChatLLM(
            [
                CompletionResult(tool_calls=[ToolCall(id="pf-1", name="add_to_cart", arguments={"dish_id": "D0001", "quantity": 1})]),
                CompletionResult(text="Added."),
            ]
        )
        with patch("app.api.routes.chat.persist_chat_turn", side_effect=RuntimeError("db write failed")):
            async with self._http() as http:
                r_pf = await http.post("/api/chat", json={"message": "add D0001"}, headers=headers)
                evs_pf = parse_sse(r_pf.text)
                self.assertEqual(evs_pf[-1][1]["outcome"], "final_answer")
                self.assertEqual(evs_pf[-1][1]["response_mode"], "verified_mutation")
        async with get_session_factory()() as session:
            qty = (
                await session.execute(
                    select(CartItem.quantity)
                    .join(Cart, Cart.id == CartItem.cart_id)
                    .where(Cart.user_id == uid, CartItem.dish_id == "D0001")
                )
            ).scalar_one()
        self.assertEqual(qty, 1)

    async def test_no_db_connection_held_across_llm_concurrency_and_disconnect(self):
        uid, headers = await self._create_user_and_headers(diet="veg", budget=400)
        entered = asyncio.Event()
        release = asyncio.Event()
        checked_out_during_llm = []

        async def slow_llm(_messages, _tools):
            checked_out_during_llm.append(get_engine().pool.checkedout())
            entered.set()
            await release.wait()
            return CompletionResult(text="Finished.")

        self.app.state.chat_llm_client = ScriptedChatLLM([slow_llm, CompletionResult(text="After.")])
        async with self._http() as http:
            task1 = asyncio.create_task(
                http.post("/api/chat", json={"message": "first slow"}, headers=headers)
            )
            await entered.wait()
            self.assertEqual(checked_out_during_llm, [0])

            # Concurrent same-user turn is rejected with 409 CONFLICT.
            r_dup = await http.post("/api/chat", json={"message": "overlapping"}, headers=headers)
            self.assertEqual(r_dup.status_code, 409)

            release.set()
            r1 = await task1
            self.assertEqual(r1.status_code, 200)
            self.assertEqual(self.app.state.chat_guard.active_count, 0)

            # Subsequent turn succeeds once lock releases.
            r2 = await http.post("/api/chat", json={"message": "next"}, headers=headers)
            self.assertEqual(r2.status_code, 200)

        # Disconnect/cancellation mid-turn cleans up guard and owned client without hanging.
        owned_entered = asyncio.Event()
        owned_client = ScriptedChatLLM(
            [
                lambda _m, _t: _wait_forever(owned_entered),
            ]
        )
        delattr(self.app.state, "chat_llm_client")
        with patch("app.agent.build_llm_client", return_value=owned_client):
            async with self._http() as http:
                task_cancel = asyncio.create_task(
                    http.post("/api/chat", json={"message": "cancel me"}, headers=headers)
                )
                await owned_entered.wait()
                task_cancel.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await task_cancel
        await asyncio.sleep(0)
        self.assertTrue(owned_client.closed)
        self.assertEqual(self.app.state.chat_guard.active_count, 0)

    async def test_structured_json_redaction_and_persisted_audit_rows(self):
        fake_groq = "gsk_" + "FakeGroqKeyForUnitTest1234567890"
        fake_jwt = "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiJ1c2VyMSJ9.c2lnbmF0dXJl"
        fake_pw = "FakePass!987"
        raw_nested = {
            "count": 3,
            "ratio": 1.5,
            "ok": True,
            "empty": None,
            "non_finite": float("inf"),
            "password": fake_pw,
            "token": "opaque-token-value",
            "authorization": {"scheme": "Bearer", "raw": fake_jwt},
            "api_key": fake_groq,
            "secret": "top-secret-value",
            "note": f'escaped "quote" \\ backslash {{braces}} ₹ {fake_groq} {fake_jwt} password={fake_pw}',
            "items": [
                {"label": "safe", "groq_api_key": fake_groq},
                f"tuple-item {fake_jwt}",
            ],
            "tuple_vals": (1, f"pw password={fake_pw}", False),
        }
        redacted = _redact_json_value(raw_nested)
        self.assertEqual(redacted["count"], 3)
        self.assertEqual(redacted["ratio"], 1.5)
        self.assertIs(redacted["ok"], True)
        self.assertIsNone(redacted["empty"])
        self.assertEqual(redacted["non_finite"], "[NON_FINITE_FLOAT]")
        for sensitive_key in ("password", "token", "authorization", "api_key", "secret"):
            self.assertEqual(redacted[sensitive_key], "[REDACTED]")
        self.assertEqual(redacted["items"][0]["groq_api_key"], "[REDACTED]")
        self.assertEqual(redacted["items"][0]["label"], "safe")
        self.assertIn('escaped "quote" \\ backslash {braces} ₹', redacted["note"])
        self.assertEqual(redacted["tuple_vals"][0], 1)
        self.assertIs(redacted["tuple_vals"][2], False)
        encoded = json.dumps(redacted, ensure_ascii=False, allow_nan=False)
        parsed_back = json.loads(encoded)
        self.assertIsInstance(parsed_back, dict)
        for leak in (fake_groq, fake_jwt, fake_pw, "opaque-token-value", "top-secret-value"):
            self.assertNotIn(leak, encoded)

        # Persist through persist_chat_turn and verify actual database rows.
        uid, _ = await self._create_user_and_headers()
        rec = ToolAuditRecord(
            tool="add_to_cart",
            arguments={"password": fake_pw, "note": f'quoted "{fake_groq}" \\ {{ok}}'},
            status="rejected",
            error_code="VALIDATION",
            summary={"token": "tok-val", "jwt_seen": fake_jwt, "price": 343},
        )
        async with get_session_factory()() as session:
            await persist_chat_turn(
                session,
                uid,
                user_message=f"my password={fake_pw} key {fake_groq} tok {fake_jwt}",
                assistant_message=f"Rejected safely (no {fake_groq} or {fake_jwt}).",
                tool_records=[rec],
            )
        async with get_session_factory()() as session:
            rows = (
                await session.execute(
                    select(ChatMessageRow)
                    .where(ChatMessageRow.user_id == uid)
                    .order_by(ChatMessageRow.id.asc())
                )
            ).scalars().all()
        self.assertEqual([r.role for r in rows], ["user", "tool", "assistant"])
        dumped = json.dumps(
            [{"content": r.content, "payload": r.tool_payload} for r in rows],
            ensure_ascii=False,
        )
        for leak in (fake_groq, fake_jwt, fake_pw, "tok-val"):
            self.assertNotIn(leak, dumped)
        self.assertEqual(rows[1].tool_payload["arguments"]["password"], "[REDACTED]")
        self.assertEqual(rows[1].tool_payload["summary"]["token"], "[REDACTED]")
        self.assertEqual(rows[1].tool_payload["summary"]["price"], 343)

    async def test_cancellation_during_persistence_attempts_once(self):
        uid, headers = await self._create_user_and_headers(diet="veg", budget=400)
        persist_started = asyncio.Event()
        persist_calls = 0

        async def blocking_persist(*_args, **_kwargs):
            nonlocal persist_calls
            persist_calls += 1
            persist_started.set()
            await asyncio.Event().wait()

        owned_client = ScriptedChatLLM(
            [
                CompletionResult(
                    tool_calls=[
                        ToolCall(id="cp-1", name="add_to_cart", arguments={"dish_id": "D0001", "quantity": 1})
                    ]
                ),
                CompletionResult(text="Added."),
            ]
        )
        with (
            patch("app.agent.build_llm_client", return_value=owned_client),
            patch("app.api.routes.chat.persist_chat_turn", side_effect=blocking_persist),
        ):
            async with self._http() as http:
                task = asyncio.create_task(
                    http.post("/api/chat", json={"message": "add D0001"}, headers=headers)
                )
                await persist_started.wait()
                task.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await task

        self.assertEqual(persist_calls, 1)
        self.assertTrue(owned_client.closed)
        self.assertEqual(self.app.state.chat_guard.active_count, 0)
        async with get_session_factory()() as session:
            qty = (
                await session.execute(
                    select(CartItem.quantity)
                    .join(Cart, Cart.id == CartItem.cart_id)
                    .where(Cart.user_id == uid, CartItem.dish_id == "D0001")
                )
            ).scalar_one()
            row_count = (
                await session.execute(
                    select(func.count(ChatMessageRow.id)).where(ChatMessageRow.user_id == uid)
                )
            ).scalar_one()
        self.assertEqual(qty, 1)
        self.assertEqual(row_count, 0)

    async def test_agent_context_init_failure_releases_guard(self):
        _, headers = await self._create_user_and_headers(diet="veg", budget=400)
        self.app.state.chat_llm_client = ScriptedChatLLM([CompletionResult(text="Recovered.")])
        with patch("app.agent.AgentContext", side_effect=RuntimeError("context init boom")):
            async with self._http() as http:
                r_fail = await http.post("/api/chat", json={"message": "hello"}, headers=headers)
                self.assertEqual(r_fail.status_code, 500)
                self.assertEqual(r_fail.json()["error"]["code"], "INTERNAL_ERROR")
        self.assertEqual(self.app.state.chat_guard.active_count, 0)

        async with self._http() as http:
            r_ok = await http.post("/api/chat", json={"message": "hello again"}, headers=headers)
            self.assertEqual(r_ok.status_code, 200)
            self.assertEqual(parse_sse(r_ok.text)[-1][1]["outcome"], "final_answer")
        self.assertEqual(self.app.state.chat_guard.active_count, 0)


async def _wait_forever(started: asyncio.Event):
    started.set()
    await asyncio.Event().wait()


if __name__ == "__main__":
    unittest.main()
