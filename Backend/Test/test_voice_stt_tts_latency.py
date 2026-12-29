import io
import json
import sys
import time
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, Mock, patch
from uuid import uuid4

if "edge_tts" not in sys.modules:
    sys.modules["edge_tts"] = MagicMock()

from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient

from app.api.endpoints.chat_ai import router
from app.core.deps import get_current_profile


class VoiceSttTtsLatencyTests(unittest.IsolatedAsyncioTestCase):
    """Đo thời gian nói chuyện với AI, gồm STT (Speech-to-Text), chấm phát âm và TTS (Text-to-Speech)."""

    def setUp(self):
        self.profile = {"id": "learner-voice-id", "current_level": "A2", "timezone": "UTC"}
        self.conversation_id = uuid4()
        self.conversation_table = Mock()
        self.message_table = Mock()

        self.conversation_table.select.return_value.eq.return_value.eq.return_value.limit.return_value.execute.return_value = SimpleNamespace(
            data=[{"language_code": "en"}]
        )
        self.message_table.select.return_value.eq.return_value.order.return_value.limit.return_value.execute.return_value = SimpleNamespace(
            data=[
                {"sender_type": "ai", "content": "Tell me about your hobby."},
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
        self.sample_audio = b"RIFF" + b"\x00" * 64

    async def test_stt_transcribe_voice_latency(self):
        """Đo thời gian STT qua endpoint POST /transcribe-voice."""
        stt_elapsed_ms = 0.0

        async def fake_cloud_stt(*_args, **_kwargs) -> str:
            nonlocal stt_elapsed_ms
            t0 = time.perf_counter()
            result = "I like reading books every evening."
            stt_elapsed_ms = (time.perf_counter() - t0) * 1000
            return result

        with patch("app.api.endpoints.chat_ai.settings") as mock_settings, patch(
            "app.api.endpoints.chat_ai.transcribe_audio_cloud", side_effect=fake_cloud_stt
        ):
            mock_settings.USE_LOCAL_WHISPER = False
            async with AsyncClient(transport=ASGITransport(app=self.app), base_url="http://test", trust_env=False) as http:
                t_start = time.perf_counter()
                response = await http.post(
                    "/api/v1/chat-ai/transcribe-voice",
                    data={"conversation_id": str(self.conversation_id)},
                    files={"audio": ("voice.webm", io.BytesIO(self.sample_audio), "audio/webm")},
                )
                total_ms = (time.perf_counter() - t_start) * 1000

        print(f"[LATENCY][STT] transcribe-voice: total={total_ms:.2f} ms (stt_core={stt_elapsed_ms:.2f} ms)")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["data"]["transcript"], "I like reading books every evening.")
        self.assertGreater(total_ms, 0.0)

    async def test_tts_synthesize_audio_latency(self):
        """Đo thời gian TTS qua endpoint POST /tts."""
        fake_mp3 = b"ID3" + b"\xff\xfb" * 32

        async def fake_edge_stream():
            yield {"type": "audio", "data": fake_mp3}

        fake_comm = Mock()
        fake_comm.stream.return_value = fake_edge_stream()

        with patch("app.api.endpoints.chat_ai.edge_tts.Communicate", return_value=fake_comm):
            async with AsyncClient(transport=ASGITransport(app=self.app), base_url="http://test", trust_env=False) as http:
                t_start = time.perf_counter()
                response = await http.post(
                    "/api/v1/chat-ai/tts",
                    json={
                        "text": "Great job! What kind of books do you enjoy most?",
                        "language": "English",
                        "provider": "edge",
                        "speed": 1.0,
                    },
                )
                tts_ms = (time.perf_counter() - t_start) * 1000

        print(f"[LATENCY][TTS] tts: {tts_ms:.2f} ms (bytes={len(response.content)})")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.headers["content-type"], "audio/mpeg")
        self.assertEqual(response.content, fake_mp3)
        self.assertGreater(tts_ms, 0.0)

    @patch("app.services.ai_service._complete_with_providers")
    async def test_voice_chat_end_to_end_stt_ai_tts_latency(self, complete):
        """Đo trọn vẹn 1 lượt nói chuyện với AI: STT -> AI Reply -> TTS."""
        complete.side_effect = [
            json.dumps({
                "intent": "conversation",
                "query": "",
                "response_language": "English",
            }),
            (
                "[IN_SCOPE]\n[AI Response]\nThat sounds relaxing! Who is your favorite author?\n"
                "---\n[Feedback in Vietnamese]\n{\"grammar_error\":\"\",\"corrected_sentence\":\"\",\"natural_suggestion\":\"\"}"
            ),
        ]
        stt_ms = 0.0

        async def timed_stt(*_args, **_kwargs) -> str:
            nonlocal stt_ms
            t0 = time.perf_counter()
            text = "I enjoy reading mystery novels before bed."
            stt_ms = (time.perf_counter() - t0) * 1000
            return text

        fake_mp3 = b"ID3" + b"\xaa\xbb" * 24

        async def fake_edge_stream():
            yield {"type": "audio", "data": fake_mp3}

        fake_comm = Mock()
        fake_comm.stream.return_value = fake_edge_stream()

        with patch("app.api.endpoints.chat_ai.settings") as mock_settings, patch(
            "app.api.endpoints.chat_ai.transcribe_audio_cloud", side_effect=timed_stt
        ), patch("app.api.endpoints.chat_ai.edge_tts.Communicate", return_value=fake_comm):
            mock_settings.USE_LOCAL_WHISPER = False
            async with AsyncClient(transport=ASGITransport(app=self.app), base_url="http://test", trust_env=False) as http:
                t_full_start = time.perf_counter()

                t_voice_start = time.perf_counter()
                voice_resp = await http.post(
                    "/api/v1/chat-ai/send-voice-message",
                    data={"conversation_id": str(self.conversation_id)},
                    files={"audio": ("speech.webm", io.BytesIO(self.sample_audio), "audio/webm")},
                )
                voice_chat_ms = (time.perf_counter() - t_voice_start) * 1000
                self.assertEqual(voice_resp.status_code, 200)
                ai_reply = voice_resp.json()["data"]["ai_response"]

                t_tts_start = time.perf_counter()
                tts_resp = await http.post(
                    "/api/v1/chat-ai/tts",
                    json={"text": ai_reply, "language": "English", "provider": "edge", "speed": 1.0},
                )
                tts_ms = (time.perf_counter() - t_tts_start) * 1000

                full_turn_ms = (time.perf_counter() - t_full_start) * 1000

        print(
            f"[LATENCY][VOICE-TURN] STT={stt_ms:.2f} ms | "
            f"Voice-Chat(STT+AI)={voice_chat_ms:.2f} ms | "
            f"TTS={tts_ms:.2f} ms | Full-Turn={full_turn_ms:.2f} ms"
        )
        self.assertEqual(tts_resp.status_code, 200)
        self.assertIn("favorite author", ai_reply)
        self.assertGreaterEqual(full_turn_ms, voice_chat_ms)

    async def test_pronunciation_turn_stt_and_eval_latency(self):
        """Đo thời gian STT + AI chấm phát âm ở POST /pronunciation-turn."""
        stt_ms = 0.0
        eval_ms = 0.0

        async def timed_stt(*_args, **_kwargs) -> str:
            nonlocal stt_ms
            t0 = time.perf_counter()
            text = "I usually drink coffee in the morning."
            stt_ms = (time.perf_counter() - t0) * 1000
            return text

        async def timed_eval(*_args, **_kwargs) -> str:
            nonlocal eval_ms
            t0 = time.perf_counter()
            payload = json.dumps({
                "pronunciation_score": 88,
                "pronunciation_feedback": "Phát âm rõ ràng, chú ý âm cuối /ŋ/ ở từ morning.",
                "grammar_error": "",
                "corrected_sentence": "",
                "natural_suggestion": "",
                "next_topic": "Thói quen buổi tối",
                "next_prompt": "What do you usually do before going to sleep?",
                "comment": "Bạn nói rất tự nhiên!",
            }, ensure_ascii=False)
            eval_ms = (time.perf_counter() - t0) * 1000
            return payload

        with patch("app.api.endpoints.chat_ai.settings") as mock_settings, patch(
            "app.api.endpoints.chat_ai.transcribe_audio_cloud", side_effect=timed_stt
        ), patch(
            "app.api.endpoints.chat_ai.AIService.evaluate_pronunciation_turn",
            new=AsyncMock(side_effect=timed_eval),
        ):
            mock_settings.USE_LOCAL_WHISPER = False
            async with AsyncClient(transport=ASGITransport(app=self.app), base_url="http://test", trust_env=False) as http:
                t_start = time.perf_counter()
                response = await http.post(
                    "/api/v1/chat-ai/pronunciation-turn",
                    data={"conversation_id": str(self.conversation_id)},
                    files={"audio": ("pronunciation.webm", io.BytesIO(self.sample_audio), "audio/webm")},
                )
                total_ms = (time.perf_counter() - t_start) * 1000

        print(
            f"[LATENCY][PRONUNCIATION] STT={stt_ms:.2f} ms | "
            f"Eval={eval_ms:.2f} ms | Total={total_ms:.2f} ms"
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["data"]["ai_feedback"]["pronunciation_score"], 88)


if __name__ == "__main__":
    unittest.main()
