import json
import sys
import time
import unittest
from types import SimpleNamespace
from unittest.mock import MagicMock, Mock, patch
from uuid import uuid4

if "edge_tts" not in sys.modules:
    sys.modules["edge_tts"] = MagicMock()

from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient

from app.api.endpoints.chat_ai import router
from app.core.deps import get_current_profile


class ChatLatencyTests(unittest.IsolatedAsyncioTestCase):
    """Đo thời gian gửi đi và trả về của tính năng Chat AI (thường & streaming)."""

    def setUp(self):
        self.profile = {"id": "learner-latency-id", "current_level": "A2", "timezone": "UTC"}
        self.conversation_id = uuid4()
        self.conversation_table = Mock()
        self.message_table = Mock()

        self.conversation_table.select.return_value.eq.return_value.eq.return_value.limit.return_value.execute.return_value = SimpleNamespace(
            data=[{"language_code": "en"}]
        )
        self.message_table.select.return_value.eq.return_value.order.return_value.limit.return_value.execute.return_value = SimpleNamespace(
            data=[
                {"sender_type": "user", "content": "Hello"},
                {"sender_type": "ai", "content": "Hi! How can I help you practice English today?"},
            ]
        )
        self.message_table.insert.return_value.execute.return_value = SimpleNamespace(data=[{}])

        self.supabase_patch = self.enterContext(patch("app.api.endpoints.chat_ai.supabase"))
        self.supabase_patch.table.side_effect = lambda name: {
            "conversations": self.conversation_table,
            "messages": self.message_table,
        }[name]
        self.enterContext(patch("app.api.endpoints.chat_ai.consume_daily_ai_call"))

        self.app = FastAPI()
        self.app.include_router(router, prefix="/api/v1/chat-ai")
        self.app.dependency_overrides[get_current_profile] = lambda: self.profile

    @patch("app.services.ai_service._complete_with_providers")
    @patch("app.services.ai_service.retrieve_context", return_value=["Present simple describes habits."])
    async def test_send_message_roundtrip_latency(self, _retrieve, complete):
        """Đo tổng thời gian gửi POST /send-message đến khi nhận đủ phản hồi JSON."""
        complete.side_effect = [
            json.dumps({
                "intent": "knowledge",
                "query": "When do we use present simple?",
                "response_language": "Vietnamese",
            }),
            (
                "[IN_SCOPE]\n[AI Response]\nThì hiện tại đơn dùng để diễn tả thói quen hàng ngày.\n"
                "---\n[Feedback in Vietnamese]\n{\"grammar_error\":\"\",\"corrected_sentence\":\"\",\"natural_suggestion\":\"\"}"
            ),
        ]

        async with AsyncClient(transport=ASGITransport(app=self.app), base_url="http://test", trust_env=False) as http:
            t_start = time.perf_counter()
            response = await http.post(
                "/api/v1/chat-ai/send-message",
                json={
                    "conversation_id": str(self.conversation_id),
                    "user_message": "Khi nào dùng thì hiện tại đơn?",
                },
            )
            elapsed_ms = (time.perf_counter() - t_start) * 1000

        print(f"[LATENCY][CHAT] send-message round-trip: {elapsed_ms:.2f} ms")
        self.assertEqual(response.status_code, 200)
        body = response.json()["data"]
        self.assertIn("thói quen", body["ai_response"])
        self.assertGreater(elapsed_ms, 0.0)
        self.assertEqual(complete.call_count, 2)

    @patch("app.services.ai_service._complete_with_providers")
    async def test_send_message_fast_path_greeting_latency(self, complete):
        """Đo thời gian phản hồi fast-path cho lời chào ngắn (bỏ qua bước LLM Planner)."""
        complete.return_value = (
            "[IN_SCOPE]\n[AI Response]\nHello! Ready to practice English today?\n"
            "---\n[Feedback in Vietnamese]\n{\"grammar_error\":\"\",\"corrected_sentence\":\"\",\"natural_suggestion\":\"\"}"
        )

        async with AsyncClient(transport=ASGITransport(app=self.app), base_url="http://test", trust_env=False) as http:
            t_start = time.perf_counter()
            response = await http.post(
                "/api/v1/chat-ai/send-message",
                json={
                    "conversation_id": str(self.conversation_id),
                    "user_message": "Hi",
                },
            )
            elapsed_ms = (time.perf_counter() - t_start) * 1000

        print(f"[LATENCY][CHAT] fast-path greeting: {elapsed_ms:.2f} ms")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(complete.call_count, 1)
        self.assertGreater(elapsed_ms, 0.0)

    @patch("app.services.ai_service._stream_with_providers")
    async def test_send_message_stream_ttft_and_total_latency(self, stream_providers):
        """Đo TTFT (thời gian tới chunk đầu tiên) và tổng thời gian stream SSE."""
        def fake_stream(*_args, **_kwargs):
            yield "[IN_SCOPE]\n[AI Response]\n"
            yield "Hello! Let's practice speaking English together. "
            yield "How was your morning?"
            yield "\n---\n[Feedback in Vietnamese]\n{\"grammar_error\":\"\",\"corrected_sentence\":\"\",\"natural_suggestion\":\"\"}"

        stream_providers.side_effect = fake_stream

        ttft_ms: float | None = None
        chunks: list[str] = []
        done_payload: dict | None = None

        async with AsyncClient(transport=ASGITransport(app=self.app), base_url="http://test", trust_env=False) as http:
            t_start = time.perf_counter()
            async with http.stream(
                "POST",
                "/api/v1/chat-ai/send-message-stream",
                json={
                    "conversation_id": str(self.conversation_id),
                    "user_message": "Hello",
                },
            ) as response:
                self.assertEqual(response.status_code, 200)
                async for line in response.aiter_lines():
                    if not line.startswith("data:"):
                        continue
                    event = json.loads(line[5:].strip())
                    if event.get("type") == "chunk":
                        if ttft_ms is None:
                            ttft_ms = (time.perf_counter() - t_start) * 1000
                        chunks.append(event["delta"])
                    elif event.get("type") == "done":
                        done_payload = event
            total_ms = (time.perf_counter() - t_start) * 1000

        print(
            f"[LATENCY][CHAT-STREAM] TTFT={ttft_ms:.2f} ms | total={total_ms:.2f} ms"
            if ttft_ms is not None
            else f"[LATENCY][CHAT-STREAM] total={total_ms:.2f} ms"
        )
        self.assertIsNotNone(ttft_ms)
        self.assertIsNotNone(done_payload)
        self.assertGreaterEqual(total_ms, ttft_ms)  # type: ignore[arg-type]
        self.assertIn("practice speaking English", "".join(chunks))


if __name__ == "__main__":
    unittest.main()
