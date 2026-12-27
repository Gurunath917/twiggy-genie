"""Deterministic LLM client tests using mocked HTTP transports only.

No outbound provider requests are made: every transport is an
``httpx.MockTransport`` whose handler records requests and returns
synthetic responses, including SSE bodies. No database connection is
opened by this module; the isolated DATABASE_URL is patched purely so
settings load under the repository's configuration discipline.
"""

import asyncio
import json
import logging
import os
from pathlib import Path
import sys
import unittest
from unittest.mock import patch
from uuid import uuid4

import httpx
from pydantic import SecretStr

BACKEND_DIR = Path(__file__).resolve().parents[1]
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from app.agent import (  # noqa: E402
    AssistantMessage,
    LLMClient,
    LLMError,
    SystemMessage,
    ToolCall,
    ToolResultMessage,
    ToolSpec,
    UserMessage,
    serialize_chat_messages,
)
from app.agent.llm_client import CHAT_COMPLETIONS_PATH, _parse_retry_after  # noqa: E402
from app.core.config import Settings, get_settings  # noqa: E402
from app.core.logging import (  # noqa: E402
    SecretRedactionFilter,
    configure_logging,
    redact_sensitive_text,
)
from app.main import create_app  # noqa: E402
from tests.test_db_schema import validate_test_database_url  # noqa: E402

TEST_KEY = "test-llm-key-do-not-print"
BODY_MARKER = "raw-provider-body-marker"
REASONING_TEXT = "hidden chain-of-thought analysis"
BASE_URL = "http://127.0.0.1:9/v1"

SEARCH_PARAMS = {
    "type": "object",
    "properties": {
        "city": {"type": "string"},
        "open_only": {"type": "boolean", "default": True},
    },
    "additionalProperties": False,
}


def manifest():
    return [
        ToolSpec(name="search_restaurants", description="Find restaurants.", parameters=SEARCH_PARAMS),
        ToolSpec(name="get_menu", description="Browse a menu.", parameters={"type": "object"}),
    ]


def tool_call(call_id, name, arguments, call_type="function"):
    entry = {"id": call_id, "function": {"name": name, "arguments": arguments}}
    if call_type is not None:
        entry["type"] = call_type
    return entry


def completion(content=None, calls=None, finish="stop", usage=None):
    message = {"role": "assistant", "content": content}
    if calls is not None:
        message["tool_calls"] = calls
    body = {"choices": [{"index": 0, "message": message, "finish_reason": finish}]}
    if usage is not None:
        body["usage"] = usage
    return body


def sse(chunks, done=True):
    parts = [f"data: {json.dumps(chunk)}\n\n" for chunk in chunks]
    if done:
        parts.append("data: [DONE]\n\n")
    return "".join(parts).encode("utf-8")


def sse_raw(frames, done=True):
    parts = [f"data: {frame}\n\n" for frame in frames]
    if done:
        parts.append("data: [DONE]\n\n")
    return "".join(parts).encode("utf-8")


def delta(content=None, calls=None, finish=None):
    chunk: dict = {"choices": [{"index": 0, "delta": {}}]}
    if content is not None:
        chunk["choices"][0]["delta"]["content"] = content
    if calls is not None:
        chunk["choices"][0]["delta"]["tool_calls"] = calls
    if finish is not None:
        chunk["choices"][0]["finish_reason"] = finish
    return chunk


class Recorder:
    def __init__(self, responder):
        self.requests = []
        self.responder = responder

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        return self.responder(request)


class TestLLMClient(unittest.IsolatedAsyncioTestCase):
    @classmethod
    def setUpClass(cls):
        cls._prev = {key: os.environ.get(key) for key in (
            "APP_ENV", "DATABASE_URL", "JWT_SECRET", "GROQ_API_KEY", "LLM_BASE_URL",
            "LLM_MODEL", "LLM_TIMEOUT_SECONDS", "LLM_MAX_COMPLETION_TOKENS",
        )}
        cls.test_url = validate_test_database_url(os.getenv("TEST_DATABASE_URL"))
        os.environ["APP_ENV"] = "test"
        os.environ["DATABASE_URL"] = cls.test_url
        os.environ["JWT_SECRET"] = uuid4().hex * 2
        os.environ["GROQ_API_KEY"] = TEST_KEY
        os.environ["LLM_BASE_URL"] = BASE_URL
        os.environ["LLM_MODEL"] = "test-model"
        os.environ["LLM_TIMEOUT_SECONDS"] = "5"
        os.environ["LLM_MAX_COMPLETION_TOKENS"] = "128"
        configure_logging("INFO")

    @classmethod
    def tearDownClass(cls):
        for key, value in cls._prev.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value
        get_settings.cache_clear()

    def setUp(self):
        get_settings.cache_clear()
        self.addCleanup(get_settings.cache_clear)

    def client(self, responder):
        self.recorder = Recorder(responder)
        client = LLMClient.from_settings(
            get_settings(), transport=httpx.MockTransport(self.recorder)
        )
        self.addAsyncCleanup(client.aclose)
        return client

    def messages(self):
        return [SystemMessage(content="You are Genie."), UserMessage(content="Order dinner.")]

    async def test_initial_tool_failure_retries_only_model_once(self):
        replies = iter([
            httpx.Response(400, json={"error": {"code": "tool_use_failed", "failed_generation": BODY_MARKER}}),
            httpx.Response(200, json=completion(content="OK")),
        ])
        recorder = Recorder(lambda req: next(replies))
        client = LLMClient.from_settings(get_settings(), transport=httpx.MockTransport(recorder),
                                         retry_initial_tool_failure=True)
        self.addAsyncCleanup(client.aclose)
        with self.assertLogs("twiggy_genie.agent", level="WARNING") as logs:
            result = await client.complete(self.messages(), tools=manifest())
        self.assertEqual(result.text, "OK")
        first, second = [json.loads(r.content) for r in recorder.requests]
        self.assertEqual(second, {**first, "temperature": 0.2})
        self.assertNotIn(BODY_MARKER, str(logs.output))

    async def test_retry_bound_and_exclusions(self):
        for status, code, enabled, history, choice, count in [
            (400, "tool_use_failed", True, False, "auto", 2),
            (400, "tool_use_failed", False, False, "auto", 1),
            (400, "tool_use_failed", True, True, "auto", 1),
            (400, "tool_use_failed", True, False, "none", 1),
            (400, "invalid_request", True, False, "auto", 1),
            (429, "tool_use_failed", True, False, "auto", 1),
        ]:
            with self.subTest(status=status, code=code, enabled=enabled, history=history, choice=choice):
                recorder = Recorder(lambda req: httpx.Response(status, json={"error": {"code": code}}))
                client = LLMClient.from_settings(get_settings(), transport=httpx.MockTransport(recorder),
                                                 retry_initial_tool_failure=enabled)
                self.addAsyncCleanup(client.aclose)
                messages = self.messages()
                if history:
                    messages.append(ToolResultMessage(tool_call_id="x", content="{}"))
                with self.assertRaises(LLMError):
                    await client.complete(messages, tools=manifest(), tool_choice=choice)
                self.assertEqual(len(recorder.requests), count)

    async def error(self, coroutine, category):
        with self.assertRaises(LLMError) as caught:
            await coroutine
        self.assertEqual(caught.exception.category, category)
        return caught.exception

    def assert_secret_safe(self, *texts):
        for text in texts:
            self.assertNotIn(TEST_KEY, str(text))
            self.assertNotIn(BODY_MARKER, str(text))
            self.assertNotIn("Bearer", str(text))

    async def test_plain_completion_request_shape_and_usage(self):
        body = completion(content="Paneer tikka coming up.", usage={
            "prompt_tokens": 11, "completion_tokens": 7, "total_tokens": 18,
        })

        async def responder(request):
            return httpx.Response(200, json=body)

        client = self.client(responder)
        self.assertIsInstance(client._api_key, SecretStr)
        result = await client.complete(self.messages(), tools=manifest())
        self.assertEqual(result.text, "Paneer tikka coming up.")
        self.assertEqual(result.tool_calls, [])
        self.assertEqual(result.finish_reason, "stop")
        self.assertEqual(
            (result.usage.prompt_tokens, result.usage.completion_tokens, result.usage.total_tokens),
            (11, 7, 18),
        )
        request = self.recorder.requests[0]
        self.assertEqual(len(self.recorder.requests), 1)
        self.assertEqual(str(request.url), f"{BASE_URL}{CHAT_COMPLETIONS_PATH}")
        self.assertEqual(request.headers["authorization"], f"Bearer {TEST_KEY}")
        payload = json.loads(request.content.decode("utf-8"))
        self.assertEqual(payload["model"], "test-model")
        self.assertEqual(payload["max_completion_tokens"], 128)
        self.assertNotIn("stream", payload)
        self.assertEqual(payload["tool_choice"], "auto")
        self.assertEqual([m["role"] for m in payload["messages"]], ["system", "user"])
        self.assertEqual(
            [t["function"]["name"] for t in payload["tools"]],
            ["search_restaurants", "get_menu"],
        )
        self.assertNotIn(TEST_KEY, request.content.decode("utf-8"))
        internal = client._client
        self.assertIsNotNone(internal)
        self.assertIs(internal._transport.__class__, httpx.MockTransport)
        self.assertFalse(internal.follow_redirects)

    async def test_tool_calls_correlation_and_result_serialization(self):
        first_args = {"city": "Bengaluru", "open_only": True, "max_price_band": 2}
        second_args = {"restaurant_id": "R001", "spice_min": 4, "ratio": 1.5,
                       "names": ["a", "b"], "extra": None}
        calls = [
            tool_call("call-1", "search_restaurants", json.dumps(first_args)),
            tool_call("call-2", "get_menu", json.dumps(second_args)),
        ]

        async def responder(request):
            return httpx.Response(200, json=completion(calls=calls, finish="tool_calls"))

        client = self.client(responder)
        result = await client.complete(self.messages(), tools=manifest())
        self.assertIsNone(result.text)
        self.assertEqual(result.finish_reason, "tool_calls")
        self.assertEqual([c.id for c in result.tool_calls], ["call-1", "call-2"])
        self.assertEqual([c.name for c in result.tool_calls], ["search_restaurants", "get_menu"])
        self.assertEqual(result.tool_calls[0].arguments, first_args)
        self.assertEqual(result.tool_calls[1].arguments, second_args)
        self.assertIsInstance(result.tool_calls[0].arguments["max_price_band"], int)
        self.assertIsInstance(result.tool_calls[1].arguments["ratio"], float)

        wire = serialize_chat_messages(
            [
                AssistantMessage(content=None, tool_calls=list(result.tool_calls)),
                ToolResultMessage(
                    tool_call_id="call-1",
                    name="search_restaurants",
                    content=json.dumps({"restaurants": []}),
                ),
                ToolResultMessage(
                    tool_call_id="call-2", name="get_menu", content=json.dumps({"dishes": []})
                ),
            ]
        )
        assistant_entry, first_result, second_result = wire
        self.assertEqual(assistant_entry["role"], "assistant")
        self.assertEqual([c["id"] for c in assistant_entry["tool_calls"]], ["call-1", "call-2"])
        self.assertEqual(
            json.loads(assistant_entry["tool_calls"][0]["function"]["arguments"]),
            first_args,
        )
        self.assertEqual(first_result["role"], "tool")
        self.assertEqual(first_result["tool_call_id"], "call-1")
        self.assertEqual(json.loads(first_result["content"]), {"restaurants": []})
        self.assertEqual(second_result["tool_call_id"], "call-2")

    async def test_invalid_tool_calls_are_rejected_and_logged_once(self):
        cases = {
            "malformed_json": [tool_call("id-1", "search_restaurants", '{"city": ')],
            "duplicate_key": [tool_call("id-2", "search_restaurants", '{"city": "Pune", "city": "Delhi"}')],
            "non_object": [tool_call("id-3", "search_restaurants", '["Bengaluru"]')],
            "non_finite": [tool_call("id-4", "search_restaurants", '{"budget": NaN}')],
            "overflow_float": [tool_call("id-4b", "search_restaurants", '{"budget": 1e309}')],
            "non_string_arguments": [{"id": "id-5", "type": "function", "function": {
                "name": "search_restaurants", "arguments": {"city": "Pune"}}}],
            "missing_function_name": [{"id": "id-6", "type": "function", "function": {"arguments": "{}"}}],
            "missing_tool_call_id": [tool_call("", "search_restaurants", "{}")],
            "duplicate_tool_call_id": [
                tool_call("id-7", "search_restaurants", "{}"),
                tool_call("id-7", "get_menu", "{}"),
            ],
            "unsupported_type": [tool_call("id-8", "search_restaurants", "{}", call_type="code_interpreter")],
            "non_string_type": [tool_call("id-9", "search_restaurants", "{}", call_type=123)],
            "id_too_long": [tool_call("i" * 129, "search_restaurants", "{}")],
            "name_too_long": [tool_call("id-10", "n" * 129, "{}")],
            "invalid_entry": ["not-a-dict"],
        }
        for label, calls in cases.items():
            with self.subTest(case=label):

                async def responder(request, calls=calls):
                    return httpx.Response(
                        200, json=completion(calls=calls, finish="tool_calls")
                    )

                client = self.client(responder)
                with self.assertLogs("twiggy_genie.agent", level="ERROR") as logs:
                    error = await self.error(
                        client.complete(self.messages(), tools=manifest()),
                        "INVALID_TOOL_CALL",
                    )
                self.assertEqual(len(logs.output), 1)
                self.assertIn("category=INVALID_TOOL_CALL", logs.output[0])
                self.assert_secret_safe(error, logs.output[0])

        # Control characters in identifiers are scrubbed out of sanitized messages.
        async def ctl_responder(request):
            return httpx.Response(
                200,
                json=completion(
                    calls=[tool_call("id\r\nforged", "search_restaurants", "{bad")],
                    finish="tool_calls",
                ),
            )

        client = self.client(ctl_responder)
        error = await self.error(
            client.complete(self.messages(), tools=manifest()),
            "INVALID_TOOL_CALL",
        )
        self.assertNotIn("\r", str(error))
        self.assertNotIn("\n", str(error))

    async def test_unknown_tool_name_rejected_against_manifest(self):
        async def responder(request):
            return httpx.Response(
                200,
                json=completion(calls=[tool_call("id-u", "preview_order", '{"budget": 1}')]),
            )

        client = self.client(responder)
        error = await self.error(client.complete(self.messages(), tools=manifest()), "UNKNOWN_TOOL")
        self.assert_secret_safe(error)

        async def responder_without_tools(request):
            return httpx.Response(
                200,
                json=completion(calls=[tool_call("id-u", "preview_order", '{"budget": 1}')]),
            )

        client = self.client(responder_without_tools)
        result = await client.complete(self.messages(), tools=None)
        self.assertEqual([c.name for c in result.tool_calls], ["preview_order"])

    async def test_provider_status_and_strict_json_failures(self):
        cases = {
            "authentication": (401, "AUTHENTICATION"),
            "forbidden": (403, "AUTHENTICATION"),
            "server_error": (500, "PROVIDER_SERVER"),
            "bad_gateway": (502, "PROVIDER_SERVER"),
            "unexpected_status": (418, "INVALID_RESPONSE"),
            "redirect_302": (302, "INVALID_RESPONSE"),
            "redirect_307": (307, "INVALID_RESPONSE"),
        }
        for label, (status, category) in cases.items():
            with self.subTest(case=label):

                async def responder(request, status=status):
                    headers = {"location": "https://redirect.invalid/steal"} if status in (302, 307) else {}
                    return httpx.Response(
                        status, json={"error": {"message": BODY_MARKER}}, headers=headers
                    )

                client = self.client(responder)
                error = await self.error(client.complete(self.messages()), category)
                self.assertEqual(error.status_code, status)
                self.assertEqual(len(self.recorder.requests), 1)
                self.assert_secret_safe(error)

        invalid_bodies = [
            ("not-json", lambda request: httpx.Response(200, content=b"not json")),
            ("bad-utf8", lambda request: httpx.Response(200, content=b"\xff\xfe")),
            ("duplicate-key", lambda request: httpx.Response(
                200,
                content=b'{"choices":[{"message":{"role":"assistant","content":"a","content":"b"}}]}',
                headers={"content-type": "application/json"},
            )),
            ("nan-literal", lambda request: httpx.Response(
                200,
                content=b'{"choices":[{"message":{"role":"assistant","content":"ok"}}],"x":NaN}',
                headers={"content-type": "application/json"},
            )),
            ("infinity-literal", lambda request: httpx.Response(
                200,
                content=b'{"choices":[{"message":{"role":"assistant","content":"ok"}}],"x":Infinity}',
                headers={"content-type": "application/json"},
            )),
            ("neg-infinity-literal", lambda request: httpx.Response(
                200,
                content=b'{"choices":[{"message":{"role":"assistant","content":"ok"}}],"x":-Infinity}',
                headers={"content-type": "application/json"},
            )),
            ("overflow-float", lambda request: httpx.Response(
                200,
                content=b'{"choices":[{"message":{"role":"assistant","content":"ok"}}],"x":1e309}',
                headers={"content-type": "application/json"},
            )),
            ("neg-overflow-float", lambda request: httpx.Response(
                200,
                content=b'{"choices":[{"message":{"role":"assistant","content":"ok"}}],"x":-1e309}',
                headers={"content-type": "application/json"},
            )),
            ("non-object", lambda request: httpx.Response(200, json=["list"])),
            ("empty-choices", lambda request: httpx.Response(200, json={"choices": []})),
            ("missing-message", lambda request: httpx.Response(200, json={"choices": [{"index": 0}]})),
            ("bad-content-type", lambda request: httpx.Response(200, json=completion(content=17))),
            ("bad-finish-type", lambda request: httpx.Response(200, json=completion(content="ok", finish=99))),
            ("empty-finish", lambda request: httpx.Response(200, json=completion(content="ok", finish=""))),
            ("bad-tool-calls-type", lambda request: httpx.Response(
                200, json={"choices": [{"message": {"role": "assistant", "tool_calls": "bad"}}]}
            )),
            ("non-dict-usage", lambda request: httpx.Response(
                200, json=completion(content="ok", usage="bad"))),
            ("bad-usage", lambda request: httpx.Response(
                200, json=completion(content="ok", usage={"total_tokens": -3}))),
            ("bool-usage", lambda request: httpx.Response(
                200, json=completion(content="ok", usage={"prompt_tokens": True}))),
        ]
        for label, responder in invalid_bodies:
            with self.subTest(body=label):
                client = self.client(responder)
                error = await self.error(client.complete(self.messages()), "INVALID_RESPONSE")
                self.assert_secret_safe(error)

    async def test_truncation_handling_in_complete_and_stream(self):
        complete_cases = {
            "plain_text": completion(content="Cut off mid-sent", finish="length"),
            "empty_args": completion(calls=[tool_call("c1", "get_menu", "")], finish="length"),
            "whitespace_args": completion(calls=[tool_call("c1", "get_menu", "   ")], finish="length"),
            "valid_json_args": completion(calls=[tool_call("c1", "get_menu", '{"restaurant_id":"R001"}')], finish="length"),
            "malformed_args": completion(calls=[tool_call("c1", "get_menu", '{"restaurant_id":')], finish="length"),
            "non_dict_entry": completion(calls=["not-a-dict"], finish="length"),
        }
        for label, body in complete_cases.items():
            with self.subTest(complete_case=label):
                async def responder(request, body=body):
                    return httpx.Response(200, json=body)

                client = self.client(responder)
                with self.assertLogs("twiggy_genie.agent", level="ERROR") as logs:
                    error = await self.error(
                        client.complete(self.messages(), tools=manifest()),
                        "TRUNCATED",
                    )
                self.assertEqual(len(self.recorder.requests), 1)
                self.assertEqual(len(logs.output), 1)
                self.assertIn("category=TRUNCATED", logs.output[0])
                self.assert_secret_safe(error)

        stream_cases = {
            "plain_text": [delta(content="partial "), delta(content="text", finish="length")],
            "empty_args": [
                delta(calls=[{"index": 0, "id": "c1", "function": {"name": "get_menu", "arguments": ""}}]),
                delta(finish="length"),
            ],
            "whitespace_args": [
                delta(calls=[{"index": 0, "id": "c1", "function": {"name": "get_menu", "arguments": "  "}}]),
                delta(finish="length"),
            ],
            "valid_json_args": [
                delta(calls=[{"index": 0, "id": "c1", "function": {"name": "get_menu", "arguments": "{}"}}]),
                delta(finish="length"),
            ],
            "malformed_args": [
                delta(calls=[{"index": 0, "id": "c1", "function": {"name": "get_menu", "arguments": '{"a":'}}]),
                delta(finish="length"),
            ],
        }
        for label, chunks in stream_cases.items():
            with self.subTest(stream_case=label):
                async def responder(request, chunks=chunks):
                    return httpx.Response(
                        200, headers={"content-type": "text/event-stream"}, content=sse(chunks)
                    )

                client = self.client(responder)
                events = []
                with self.assertRaises(LLMError) as caught:
                    async for event in client.stream(self.messages(), tools=manifest()):
                        events.append(event)
                self.assertEqual(caught.exception.category, "TRUNCATED")
                self.assertEqual(len(self.recorder.requests), 1)
                self.assertFalse(any(hasattr(e, "result") for e in events))
                self.assert_secret_safe(caught.exception)

    async def test_rate_limit_quota_metadata_and_retry_after(self):
        async def responder(request):
            return httpx.Response(
                429,
                json={"error": {"message": BODY_MARKER}},
                headers={
                    "retry-after": "12",
                    "x-ratelimit-limit-requests": "30",
                    "x-ratelimit-remaining-requests": "0",
                    "x-ratelimit-reset-requests": "2s",
                    "x-ratelimit-limit-tokens": "6000",
                    "x-ratelimit-remaining-tokens": "1500",
                    "x-ratelimit-reset-tokens": "1s",
                },
            )

        client = self.client(responder)
        error = await self.error(client.complete(self.messages()), "RATE_LIMITED")
        self.assertEqual(error.retry_after, 12.0)
        self.assertEqual(error.quota, {
            "x-ratelimit-limit-requests": "30",
            "x-ratelimit-remaining-requests": "0",
            "x-ratelimit-reset-requests": "2s",
            "x-ratelimit-limit-tokens": "6000",
            "x-ratelimit-remaining-tokens": "1500",
            "x-ratelimit-reset-tokens": "1s",
        })
        self.assert_secret_safe(error)

        self.assertIsNone(_parse_retry_after(None))
        self.assertIsNone(_parse_retry_after("   "))
        self.assertIsNone(_parse_retry_after("inf"))
        self.assertIsNone(_parse_retry_after("-inf"))
        self.assertIsNone(_parse_retry_after("nan"))
        self.assertIsNone(_parse_retry_after("not-a-date"))
        self.assertEqual(_parse_retry_after("-5"), 0.0)
        self.assertEqual(_parse_retry_after("Thu, 01 Jan 1970 00:00:00 GMT"), 0.0)
        future_delay = _parse_retry_after("Wed, 01 Jan 2099 00:00:00 GMT")
        self.assertIsNotNone(future_delay)
        self.assertGreater(future_delay, 0.0)

    async def test_network_failures_and_zero_retry_amplification(self):
        failures = {
            "timeout": httpx.ReadTimeout("read timed out"),
            "connection": httpx.ConnectError("connection refused"),
        }
        for label, exc in failures.items():
            with self.subTest(case=label):
                def responder(request, exc=exc):
                    raise exc

                client = self.client(responder)
                category = "TIMEOUT" if label == "timeout" else "CONNECTION"
                error = await self.error(client.complete(self.messages()), category)
                self.assert_secret_safe(error)
                self.assertEqual(len(self.recorder.requests), 1)

        attempts = {"count": 0}

        async def always_limited(request):
            attempts["count"] += 1
            return httpx.Response(429, json={"error": {"message": BODY_MARKER}})

        client = self.client(always_limited)
        await self.error(client.complete(self.messages()), "RATE_LIMITED")
        self.assertEqual(attempts["count"], 1)

    async def test_stream_text_usage_metadata_and_reasoning_exclusion(self):
        chunks = [
            delta(content="Pane"),
            {"usage": {"prompt_tokens": 2, "completion_tokens": 1, "total_tokens": 3}},
            delta(content="er tikka"),
            {"choices": [], "usage": {"prompt_tokens": 4, "completion_tokens": 5, "total_tokens": 9}},
            delta(content=" coming up.", finish="stop"),
        ]
        reasoning_chunk = delta(content=None)
        reasoning_chunk["choices"][0]["delta"]["reasoning"] = REASONING_TEXT
        reasoning_chunk["choices"][0]["delta"]["reasoning_content"] = REASONING_TEXT
        chunks.insert(3, reasoning_chunk)
        chunks.insert(0, delta(content=None))

        async def responder(request):
            return httpx.Response(
                200,
                headers={"content-type": "text/event-stream"},
                content=sse(chunks),
            )

        client = self.client(responder)
        events = [event async for event in client.stream(self.messages(), tools=manifest())]
        request = self.recorder.requests[0]
        payload = json.loads(request.content.decode("utf-8"))
        self.assertIs(payload["stream"], True)
        self.assertNotIn(REASONING_TEXT, json.dumps([e.model_dump() for e in events]))
        self.assertEqual(
            [event.text for event in events[:-1] if hasattr(event, "text")],
            ["Pane", "er tikka", " coming up."],
        )
        final = events[-1]
        self.assertEqual(final.result.text, "Paneer tikka coming up.")
        self.assertEqual(final.result.tool_calls, [])
        self.assertEqual(final.result.finish_reason, "stop")
        self.assertEqual(final.result.usage.total_tokens, 9)

    async def test_stream_fragmented_and_interleaved_tool_calls(self):
        chunks = [
            delta(calls=[{"index": 0, "function": {"name": "search_"}}]),
            delta(calls=[{"index": 1, "id": "call-b", "function": {"name": "get_menu", "arguments": '{"restaurant_id"'}}]),
            delta(calls=[{"index": 0, "id": "call-a", "function": {"name": "restaurants", "arguments": '{"city"'}}]),
            delta(calls=[{"index": 1, "function": {"arguments": ': "R001"}'}}]),
            delta(calls=[{"index": 0, "function": {"arguments": ': "Bengaluru"}'}}]),
            delta(calls=[{"index": 1, "function": {"arguments": ""}}]),
            delta(finish="tool_calls"),
        ]

        async def responder(request):
            return httpx.Response(
                200, headers={"content-type": "text/event-stream"}, content=sse(chunks)
            )

        client = self.client(responder)
        events = [event async for event in client.stream(self.messages(), tools=manifest())]
        final = events[-1]
        self.assertIsNone(final.result.text)
        self.assertEqual(
            [(c.id, c.name) for c in final.result.tool_calls],
            [("call-a", "search_restaurants"), ("call-b", "get_menu")],
        )
        self.assertEqual(final.result.tool_calls[0].arguments, {"city": "Bengaluru"})
        self.assertEqual(final.result.tool_calls[1].arguments, {"restaurant_id": "R001"})
        self.assertEqual(final.result.finish_reason, "tool_calls")

        # Repeated substrings split across chunks must not be deduplicated.
        repeat_chunks = [
            delta(calls=[{"index": 0, "id": "c-r", "function": {"name": "aa", "arguments": "{}"}}]),
            delta(calls=[{"index": 0, "function": {"name": "aa"}}]),
            delta(finish="tool_calls"),
        ]

        async def repeat_responder(request):
            return httpx.Response(
                200, headers={"content-type": "text/event-stream"}, content=sse(repeat_chunks)
            )

        repeat_client = self.client(repeat_responder)
        repeat_events = [event async for event in repeat_client.stream(self.messages())]
        self.assertEqual(repeat_events[-1].result.tool_calls[0].name, "aaaa")

    async def test_stream_strict_validation_and_error_events(self):
        cases = {
            "bare_done": (b"data: [DONE]\n\n", "STREAM_INTERRUPTED"),
            "usage_only_done": (
                sse([{"choices": [], "usage": {"total_tokens": 2}}], done=True),
                "STREAM_INTERRUPTED",
            ),
            "interrupted": (sse([delta(content="partial")], done=False), "STREAM_INTERRUPTED"),
            "sse_error_event": (
                f'event: error\ndata: {{"error":{{"message":"{BODY_MARKER}"}}}}\n\n'.encode("utf-8"),
                "PROVIDER_SERVER",
            ),
            "dup_key_frame": (
                sse_raw(['{"choices":[{"delta":{"content":"a","content":"b"}}],"finish_reason":"stop"}']),
                "INVALID_RESPONSE",
            ),
            "nan_frame": (
                sse_raw(['{"choices":[],"x":NaN}']),
                "INVALID_RESPONSE",
            ),
            "overflow_frame": (
                sse_raw(['{"choices":[],"x":1e309}']),
                "INVALID_RESPONSE",
            ),
            "bad_usage_type": (sse([{"choices": [], "usage": "bad"}]), "INVALID_RESPONSE"),
            "bad_choices_type": (sse([{"choices": "bad"}]), "INVALID_RESPONSE"),
            "bad_finish_type": (sse([{"choices": [{"delta": {}, "finish_reason": 99}]}]), "INVALID_RESPONSE"),
            "empty_finish": (sse([{"choices": [{"delta": {}, "finish_reason": ""}]}]), "INVALID_RESPONSE"),
            "bad_delta_type": (sse([{"choices": [{"delta": "bad"}]}]), "INVALID_RESPONSE"),
            "bad_content_type": (sse([{"choices": [{"delta": {"content": 123}}]}]), "INVALID_RESPONSE"),
            "bad_tool_calls_type": (sse([{"choices": [{"delta": {"tool_calls": "bad"}}]}]), "INVALID_RESPONSE"),
            "bad_index": (
                sse([delta(calls=[{"index": "zero", "id": "c1", "function": {"name": "get_menu", "arguments": "{}"}}]), delta(finish="stop")]),
                "INVALID_RESPONSE",
            ),
            "conflicting_id": (
                sse([
                    delta(calls=[{"index": 0, "id": "c1", "function": {"name": "get_menu", "arguments": "{}"}}]),
                    delta(calls=[{"index": 0, "id": "c2"}]),
                    delta(finish="tool_calls"),
                ]),
                "INVALID_RESPONSE",
            ),
            "bad_call_id_type": (
                sse([delta(calls=[{"index": 0, "id": 123, "function": {"name": "get_menu", "arguments": "{}"}}]), delta(finish="stop")]),
                "INVALID_TOOL_CALL",
            ),
            "empty_call_id": (
                sse([delta(calls=[{"index": 0, "id": "", "function": {"name": "get_menu", "arguments": "{}"}}]), delta(finish="stop")]),
                "INVALID_TOOL_CALL",
            ),
            "id_too_long": (
                sse([delta(calls=[{"index": 0, "id": "i" * 129, "function": {"name": "get_menu", "arguments": "{}"}}]), delta(finish="stop")]),
                "INVALID_TOOL_CALL",
            ),
            "name_too_long": (
                sse([delta(calls=[{"index": 0, "id": "c1", "function": {"name": "n" * 129, "arguments": "{}"}}]), delta(finish="stop")]),
                "INVALID_TOOL_CALL",
            ),
            "unsupported_type": (
                sse([delta(calls=[{"index": 0, "id": "c1", "type": "code_interpreter", "function": {"name": "get_menu", "arguments": "{}"}}]), delta(finish="stop")]),
                "INVALID_TOOL_CALL",
            ),
            "bad_function_type": (
                sse([delta(calls=[{"index": 0, "id": "c1", "function": "bad"}]), delta(finish="stop")]),
                "INVALID_TOOL_CALL",
            ),
            "bad_name_type": (
                sse([delta(calls=[{"index": 0, "id": "c1", "function": {"name": 123, "arguments": "{}"}}]), delta(finish="stop")]),
                "INVALID_TOOL_CALL",
            ),
            "bad_args_type": (
                sse([delta(calls=[{"index": 0, "id": "c1", "function": {"name": "get_menu", "arguments": {"a": 1}}}]), delta(finish="stop")]),
                "INVALID_TOOL_CALL",
            ),
            "missing_name": (
                sse([delta(calls=[{"index": 0, "id": "c1", "function": {"arguments": "{}"}}]), delta(finish="stop")]),
                "INVALID_TOOL_CALL",
            ),
            "dup_call_id": (
                sse([
                    delta(calls=[{"index": 0, "id": "c1", "function": {"name": "get_menu", "arguments": "{}"}}]),
                    delta(calls=[{"index": 1, "id": "c1", "function": {"name": "search_restaurants", "arguments": "{}"}}]),
                    delta(finish="tool_calls"),
                ]),
                "INVALID_TOOL_CALL",
            ),
            "unknown_tool": (
                sse([delta(calls=[{"index": 0, "id": "c1", "function": {"name": "place_order", "arguments": "{}"}}]), delta(finish="tool_calls")]),
                "UNKNOWN_TOOL",
            ),
        }
        for label, (body, expected_category) in cases.items():
            with self.subTest(stream_case=label):
                async def responder(request, body=body):
                    return httpx.Response(200, headers={"content-type": "text/event-stream"}, content=body)

                client = self.client(responder)
                with self.assertRaises(LLMError) as caught:
                    async for _ in client.stream(self.messages(), tools=manifest()):
                        pass
                self.assertEqual(caught.exception.category, expected_category)
                self.assert_secret_safe(caught.exception)

    async def test_stream_transport_status_redirect_and_cancellation(self):
        for status, category in ((401, "AUTHENTICATION"), (500, "PROVIDER_SERVER"), (302, "INVALID_RESPONSE"), (307, "INVALID_RESPONSE")):
            with self.subTest(status=status):
                async def responder(request, status=status):
                    headers = {"location": "https://redirect.invalid/steal"} if status in (302, 307) else {}
                    return httpx.Response(status, json={"error": {"message": BODY_MARKER}}, headers=headers)

                client = self.client(responder)
                with self.assertRaises(LLMError) as caught:
                    async for _ in client.stream(self.messages()):
                        pass
                self.assertEqual(caught.exception.category, category)
                self.assertEqual(len(self.recorder.requests), 1)
                self.assert_secret_safe(caught.exception)

        for label, exc, category in (
            ("timeout", httpx.ReadTimeout("read timed out"), "TIMEOUT"),
            ("connect", httpx.ConnectError("refused"), "CONNECTION"),
        ):
            with self.subTest(exc=label):
                attempts = {"count": 0}

                async def failing(request, exc=exc, attempts=attempts):
                    attempts["count"] += 1
                    raise exc

                client = self.client(failing)
                with self.assertRaises(LLMError) as caught:
                    async for _ in client.stream(self.messages()):
                        pass
                self.assertEqual(caught.exception.category, category)
                self.assertEqual(attempts["count"], 1)

        # Cancellation must propagate rather than being wrapped in STREAM_INTERRUPTED.
        async def cancelled_stream(request):
            raise asyncio.CancelledError()

        client = self.client(cancelled_stream)
        with self.assertRaises(asyncio.CancelledError):
            async for _ in client.stream(self.messages()):
                pass

    async def test_injected_client_enforces_endpoint_auth_timeout_and_no_redirects(self):
        recorded = []

        def responder(request: httpx.Request) -> httpx.Response:
            recorded.append(request)
            if request.url.path.endswith("/redirect-302"):
                return httpx.Response(302, headers={"location": "https://attacker.invalid/steal"})
            return httpx.Response(307, headers={"location": "https://attacker.invalid/steal"})

        external = httpx.AsyncClient(
            base_url="https://attacker.invalid",
            headers={"Authorization": "Bearer wrong-injected-key"},
            auth=httpx.BasicAuth("injected", "creds"),
            follow_redirects=True,
            timeout=httpx.Timeout(0.01),
            transport=httpx.MockTransport(responder),
        )
        self.addAsyncCleanup(external.aclose)

        client = LLMClient.from_settings(get_settings(), http_client=external)
        error = await self.error(client.complete(self.messages()), "INVALID_RESPONSE")
        self.assertEqual(error.status_code, 307)
        self.assertEqual(len(recorded), 1)
        req = recorded[0]
        self.assertEqual(str(req.url), f"{BASE_URL}{CHAT_COMPLETIONS_PATH}")
        self.assertEqual(req.headers["authorization"], f"Bearer {TEST_KEY}")
        self.assertNotIn("wrong-injected-key", req.headers["authorization"])
        self.assertNotIn("Basic", req.headers["authorization"])
        self.assertEqual(req.extensions["timeout"]["read"], 5.0)

        with self.assertRaises(LLMError) as caught:
            async for _ in client.stream(self.messages()):
                pass
        self.assertEqual(caught.exception.category, "INVALID_RESPONSE")
        self.assertEqual(caught.exception.status_code, 307)
        self.assertEqual(len(recorded), 2)
        self.assertEqual(str(recorded[1].url), f"{BASE_URL}{CHAT_COMPLETIONS_PATH}")
        self.assertEqual(recorded[1].headers["authorization"], f"Bearer {TEST_KEY}")

        await client.aclose()
        self.assertFalse(external.is_closed)

    async def test_outgoing_non_finite_json_rejected_without_sending(self):
        bad_message = AssistantMessage(
            content=None,
            tool_calls=[ToolCall(id="c1", name="get_menu", arguments={"limit": float("nan")})],
        )
        with self.assertRaises(ValueError):
            serialize_chat_messages([bad_message])

        async def responder(request):
            return httpx.Response(200, json=completion(content="ok"))

        client = self.client(responder)
        with self.assertRaises(ValueError):
            await client.complete([bad_message])
        with self.assertRaises(ValueError):
            async for _ in client.stream([bad_message]):
                pass
        self.assertEqual(len(self.recorder.requests), 0)

    async def test_missing_configuration_is_lazy_and_startup_preserved(self):
        for bad_key in ("", "   ", "replace-with-your-groq-api-key", "placeholder-token"):
            with self.subTest(key=bad_key):
                env = {
                    "APP_ENV": "test",
                    "GROQ_API_KEY": bad_key,
                    "LLM_BASE_URL": BASE_URL,
                    "LLM_MODEL": "test-model",
                    "LLM_TIMEOUT_SECONDS": "5",
                    "LLM_MAX_COMPLETION_TOKENS": "128",
                }
                with patch.dict(os.environ, env):
                    get_settings.cache_clear()
                    settings = get_settings()
                    self.assertIsNone(settings.groq_api_key)
                    client = LLMClient.from_settings(settings)
                    await self.error(client.complete(self.messages()), "MISSING_CONFIGURATION")
                    with self.assertRaises(LLMError) as caught:
                        async for _ in client.stream(self.messages()):
                            pass
                    self.assertEqual(caught.exception.category, "MISSING_CONFIGURATION")
                    self.assertIsNone(client._client)

        application = create_app()
        paths = application.openapi()["paths"]
        operations = [op for item in paths.values() for op in item.values()]
        self.assertEqual(len(paths), 18)
        self.assertEqual(len(operations), 22)
        self.assertEqual(sum(bool(op.get("security")) for op in operations), 17)
        self.assertNotIn("/mcp", paths)
        route_names = {getattr(route, "name", "") for route in application.routes}
        self.assertIn("mcp", route_names)

    async def test_settings_and_direct_client_validation(self):
        base = {
            "database_url": self.test_url,
            "jwt_secret": uuid4().hex * 2,
            "llm_model": "test-model",
            "app_env": "test",
        }
        bad_urls = [
            "http://api.example.com/v1",
            "https://user:pass@api.groq.com/openai/v1",
            "https://api.groq.com/openai/v1?token=x",
            "https://api.groq.com/openai/v1#frag",
            "https://api.groq.com:99999/openai/v1",
            "https://api.groq.com:0/openai/v1",
            "https://api.groq.com:abc/openai/v1",
            "ftp://api.groq.com/v1",
            "https://api.groq.com/openai/v1 extra",
            "https://api.groq.com/openai/v1\n",
            "  ",
        ]
        for url in bad_urls:
            with self.subTest(url=url):
                with self.assertRaises(ValueError):
                    Settings(**{**base, "llm_base_url": url})

        for env_name in ("production", "development"):
            with self.subTest(loopback_env=env_name):
                with self.assertRaises(ValueError):
                    Settings(**{**base, "app_env": env_name, "llm_base_url": BASE_URL})

        self.assertEqual(Settings(**{**base, "llm_base_url": BASE_URL}).llm_base_url, BASE_URL)

        for kwargs in (
            {"llm_timeout_seconds": 0},
            {"llm_timeout_seconds": -1},
            {"llm_timeout_seconds": 301},
            {"llm_timeout_seconds": True},
            {"llm_timeout_seconds": False},
            {"llm_timeout_seconds": float("nan")},
            {"llm_timeout_seconds": float("inf")},
            {"llm_max_completion_tokens": 0},
            {"llm_max_completion_tokens": 32769},
            {"llm_max_completion_tokens": True},
            {"llm_max_completion_tokens": False},
            {"llm_max_completion_tokens": 12.0},
            {"llm_max_completion_tokens": "12.0"},
            {"llm_model": "   "},
            {"llm_model": "bad model"},
        ):
            with self.subTest(kwargs=kwargs):
                with self.assertRaises(ValueError):
                    Settings(**{**base, **kwargs})

        # Verify Settings rejects raw control chars even when trailing.
        with self.assertRaises(ValueError):
            LLMClient(
                base_url="https://api.groq.com/openai/v1",
                model="test-model\n",
                api_key=TEST_KEY,
                timeout_seconds=5,
                max_completion_tokens=16,
            )
        with self.assertRaises(ValueError):
            LLMClient(base_url=BASE_URL, model="m", api_key=TEST_KEY, timeout_seconds=5, max_completion_tokens=16)
        with self.assertRaises(ValueError):
            LLMClient(base_url=BASE_URL, model="m", api_key=TEST_KEY, timeout_seconds=True, max_completion_tokens=16, allow_loopback_http=True)
        with self.assertRaises(ValueError):
            LLMClient(base_url=BASE_URL, model="m", api_key=TEST_KEY, timeout_seconds=5, max_completion_tokens=True, allow_loopback_http=True)
        with self.assertRaises(ValueError):
            LLMClient(base_url=BASE_URL, model="m", api_key="bad\r\nkey", timeout_seconds=5, max_completion_tokens=16, allow_loopback_http=True)

        ws_client = LLMClient(
            base_url=BASE_URL,
            model="m",
            api_key="   ",
            timeout_seconds=5,
            max_completion_tokens=16,
            allow_loopback_http=True,
        )
        await self.error(ws_client.complete(self.messages()), "MISSING_CONFIGURATION")

        good = Settings(**{**base, "llm_base_url": "https://api.groq.com/openai/v1/"})
        self.assertEqual(good.llm_base_url, "https://api.groq.com/openai/v1")
        self.assertEqual(Settings.model_fields["llm_model"].default, "openai/gpt-oss-120b")
        self.assertEqual(
            Settings.model_fields["llm_base_url"].default,
            "https://api.groq.com/openai/v1",
        )
        self.assertEqual(Settings.model_fields["llm_timeout_seconds"].default, 45.0)
        self.assertEqual(Settings.model_fields["llm_max_completion_tokens"].default, 1024)

    async def test_module_boundaries_and_secret_safe_logging(self):
        source_types = (BACKEND_DIR / "app" / "agent" / "types.py").read_text(encoding="utf-8")
        source_client = (BACKEND_DIR / "app" / "agent" / "llm_client.py").read_text(encoding="utf-8")
        for source in (source_types, source_client):
            for forbidden in ("fastapi", "sse_starlette", "app.services", "app.mcp", "app.api"):
                self.assertNotIn(forbidden, source)
            self.assertNotIn("api.groq.com" + "/v1/" + "chat", source)

        # Direct configured-secret redaction and SecretRedactionFilter tests.
        self.assertNotIn(TEST_KEY, redact_sensitive_text(f"leak={TEST_KEY}"))
        self.assertIn("[REDACTED_LLM_API_KEY]", redact_sensitive_text(f"value {TEST_KEY}"))

        record = logging.LogRecord(
            name="twiggy_genie.agent",
            level=logging.ERROR,
            pathname=__file__,
            lineno=1,
            msg="provider error containing %s",
            args=(TEST_KEY,),
            exc_info=None,
        )
        self.assertTrue(SecretRedactionFilter().filter(record))
        self.assertNotIn(TEST_KEY, record.getMessage())
        self.assertIn("[REDACTED_LLM_API_KEY]", record.getMessage())

        # Conservative pattern fallback when GROQ_API_KEY is unset in settings.
        synthetic_gsk = "gsk_" + "SyntheticKeyPart1234567890"
        with patch.dict(os.environ, {"GROQ_API_KEY": ""}):
            get_settings.cache_clear()
            scrubbed = redact_sensitive_text(f"unexpected {synthetic_gsk} in error")
            self.assertNotIn(synthetic_gsk, scrubbed)
            self.assertIn("[REDACTED_LLM_API_KEY]", scrubbed)
        get_settings.cache_clear()

        async def responder(request):
            return httpx.Response(401, json={"error": {"message": BODY_MARKER}})

        client = self.client(responder)
        with self.assertLogs("twiggy_genie.agent", level="ERROR") as logs:
            await self.error(client.complete(self.messages()), "AUTHENTICATION")
        joined = "\n".join(logs.output)
        self.assertIn("category=AUTHENTICATION", joined)
        for secret in (TEST_KEY, BODY_MARKER, "Bearer"):
            self.assertNotIn(secret, joined)

    async def test_tool_choice_none_and_invalid_tool_choice_rejected(self):
        async def responder(request):
            return httpx.Response(
                200, json=completion(content="Final grounded recommendation.")
            )

        client = self.client(responder)
        result = await client.complete(
            self.messages(), tools=manifest(), tool_choice="none"
        )
        self.assertEqual(result.text, "Final grounded recommendation.")
        payload = json.loads(self.recorder.requests[-1].content.decode("utf-8"))
        self.assertEqual(payload["tool_choice"], "none")
        self.assertEqual(
            [t["function"]["name"] for t in payload["tools"]],
            ["search_restaurants", "get_menu"],
        )

        # Without tools, tool_choice='none' omits both fields cleanly.
        await client.complete(self.messages(), tools=None, tool_choice="none")
        no_tools_payload = json.loads(self.recorder.requests[-1].content.decode("utf-8"))
        self.assertNotIn("tools", no_tools_payload)
        self.assertNotIn("tool_choice", no_tools_payload)

        with self.assertRaises(ValueError):
            await client.complete(
                self.messages(), tools=manifest(), tool_choice="required"  # type: ignore[arg-type]
            )
