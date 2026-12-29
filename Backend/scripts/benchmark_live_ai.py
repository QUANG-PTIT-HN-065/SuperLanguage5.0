#!/usr/bin/env python3
"""
Đo thời gian phản hồi THỰC TẾ (không mock) cho Chat AI, Voice STT, Chấm phát âm và TTS.

Hai chế độ chạy:
1. Qua HTTP API giống hệt trình duyệt web (đo cả mạng, Render cold-start, auth, DB, AI):
   python Backend/scripts/benchmark_live_ai.py --base-url https://superlanguage5-0.onrender.com --email <email> --password <pass>
   python Backend/scripts/benchmark_live_ai.py --base-url http://127.0.0.1:8000 --email <email> --password <pass>

2. Đo trực tiếp các service bằng key thật trong Backend/.env (không cần tài khoản user):
   python Backend/scripts/benchmark_live_ai.py --direct
"""

from __future__ import annotations

import argparse
import asyncio
import io
import json
import math
import os
import struct
import sys
import time
import wave
from pathlib import Path
from typing import Any

import httpx

SCRIPT_DIR = Path(__file__).resolve().parent
BACKEND_DIR = SCRIPT_DIR.parent
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))


def make_test_wav_bytes(duration_sec: float = 1.2, freq_hz: float = 440.0, sample_rate: int = 16000) -> bytes:
    """Tạo file WAV hợp lệ trong RAM (16kHz mono PCM) để test STT/Pronunciation thật."""
    buf = io.BytesIO()
    n_frames = int(duration_sec * sample_rate)
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sample_rate)
        frames = bytearray()
        for i in range(n_frames):
            # Âm lượng nhỏ để không bị coi là file rỗng hoàn toàn
            sample = int(800 * math.sin(2 * math.pi * freq_hz * (i / sample_rate)))
            frames.extend(struct.pack("<h", sample))
        wf.writeframes(bytes(frames))
    return buf.getvalue()


def _fmt_ms(ms: float | None) -> str:
    if ms is None:
        return "N/A"
    if ms >= 1000:
        return f"{ms:.0f} ms ({ms / 1000:.2f} s)"
    return f"{ms:.1f} ms"


async def benchmark_http(base_url: str, email: str, password: str, language: str) -> None:
    base = base_url.rstrip("/")
    results: list[tuple[str, str, str]] = []
    wav_bytes = make_test_wav_bytes()

    timeout = httpx.Timeout(120.0, connect=15.0)
    async with httpx.AsyncClient(timeout=timeout, trust_env=False) as client:
        # 1. Health check (đo network RTT + cold start nếu có)
        t0 = time.perf_counter()
        r = await client.get(f"{base}/health")
        health_ms = (time.perf_counter() - t0) * 1000
        results.append(("GET /health", f"HTTP {r.status_code}", _fmt_ms(health_ms)))
        if r.status_code != 200:
            print(f"❌ /health trả về HTTP {r.status_code}: {r.text[:200]}")

        # 2. Login lấy JWT thật
        t0 = time.perf_counter()
        r = await client.post(
            f"{base}/api/v1/auth/login",
            json={"email": email, "password": password},
        )
        login_ms = (time.perf_counter() - t0) * 1000
        if r.status_code != 200:
            print(f"❌ Đăng nhập thất bại (HTTP {r.status_code}): {r.text[:300]}")
            return
        token = r.json()["data"]["access_token"]
        headers = {"Authorization": f"Bearer {token}"}
        results.append(("POST /auth/login", "OK", _fmt_ms(login_ms)))

        # 3. Tạo phòng hội thoại test
        t0 = time.perf_counter()
        r = await client.post(
            f"{base}/api/v1/chat-ai/conversations",
            headers=headers,
            json={
                "title": "Benchmark Latency",
                "language_code": language,
                "practice_mode": "free-chat",
            },
        )
        conv_ms = (time.perf_counter() - t0) * 1000
        if r.status_code != 200:
            print(f"❌ Tạo conversation thất bại (HTTP {r.status_code}): {r.text[:300]}")
            return
        conv_id = r.json()["data"]["id"]
        results.append(("POST /chat-ai/conversations", "OK", _fmt_ms(conv_ms)))

        # 4. Chat Fast-path (lời chào ngắn)
        t0 = time.perf_counter()
        r = await client.post(
            f"{base}/api/v1/chat-ai/send-message",
            headers=headers,
            json={"conversation_id": conv_id, "user_message": "Hi"},
        )
        greet_ms = (time.perf_counter() - t0) * 1000
        status_txt = f"HTTP {r.status_code}"
        if r.status_code == 200:
            status_txt = f"OK ({len(r.json()['data']['ai_response'])} chars)"
        results.append(("POST /send-message (Fast-path 'Hi')", status_txt, _fmt_ms(greet_ms)))

        # 5. Chat RAG + Planner đầy đủ
        t0 = time.perf_counter()
        r = await client.post(
            f"{base}/api/v1/chat-ai/send-message",
            headers=headers,
            json={
                "conversation_id": conv_id,
                "user_message": "Giải thích ngắn gọn cách dùng thì hiện tại đơn kèm 1 ví dụ.",
            },
        )
        rag_chat_ms = (time.perf_counter() - t0) * 1000
        status_txt = f"HTTP {r.status_code}"
        if r.status_code == 200:
            status_txt = f"OK ({len(r.json()['data']['ai_response'])} chars)"
        results.append(("POST /send-message (Planner+RAG+LLM)", status_txt, _fmt_ms(rag_chat_ms)))

        # 6. Chat Streaming (đo TTFT + Total)
        ttft_ms: float | None = None
        stream_reply = ""
        stream_status = "ERROR"
        t0 = time.perf_counter()
        async with client.stream(
            "POST",
            f"{base}/api/v1/chat-ai/send-message-stream",
            headers=headers,
            json={
                "conversation_id": conv_id,
                "user_message": "Give me one short daily English sentence to practice.",
            },
        ) as resp:
            stream_status = f"HTTP {resp.status_code}"
            if resp.status_code == 200:
                async for line in resp.aiter_lines():
                    if not line.startswith("data:"):
                        continue
                    try:
                        ev = json.loads(line[5:].strip())
                    except json.JSONDecodeError:
                        continue
                    if ev.get("type") == "chunk" and ttft_ms is None:
                        ttft_ms = (time.perf_counter() - t0) * 1000
                    elif ev.get("type") == "done":
                        stream_reply = ev.get("ai_response", "")
                        stream_status = f"OK ({len(stream_reply)} chars)"
                    elif ev.get("type") == "error":
                        stream_status = f"SSE ERR: {str(ev.get('message', ''))[:40]}"
        stream_total_ms = (time.perf_counter() - t0) * 1000
        results.append(("POST /send-message-stream [TTFT]", stream_status, _fmt_ms(ttft_ms)))
        results.append(("POST /send-message-stream [TOTAL]", stream_status, _fmt_ms(stream_total_ms)))

        # 7. STT (/transcribe-voice)
        t0 = time.perf_counter()
        r = await client.post(
            f"{base}/api/v1/chat-ai/transcribe-voice",
            headers=headers,
            data={"conversation_id": conv_id},
            files={"audio": ("test.wav", io.BytesIO(wav_bytes), "audio/wav")},
        )
        stt_ms = (time.perf_counter() - t0) * 1000
        stt_status = f"HTTP {r.status_code}"
        if r.status_code == 200:
            stt_status = f"OK ({len(r.json()['data']['transcript'])} chars)"
        elif r.status_code == 422:
            stt_status = "HTTP 422 (Audio không có lời nói)"
        results.append(("POST /transcribe-voice (STT)", stt_status, _fmt_ms(stt_ms)))

        # 8. TTS (/tts)
        tts_text = stream_reply[:160] or "Hello! Let's practice speaking English together today."
        t0 = time.perf_counter()
        r = await client.post(
            f"{base}/api/v1/chat-ai/tts",
            headers=headers,
            json={"text": tts_text, "language": language, "provider": "auto", "speed": 1.0},
        )
        tts_ms = (time.perf_counter() - t0) * 1000
        tts_status = f"OK ({len(r.content)} bytes)" if r.status_code == 200 else f"HTTP {r.status_code}"
        results.append(("POST /tts (TTS)", tts_status, _fmt_ms(tts_ms)))

    _print_report(f"HTTP LIVE BENCHMARK -> {base}", results)


async def benchmark_direct(language: str) -> None:
    """Đo trực tiếp các service bằng Backend/.env (không cần HTTP server hay đăng nhập)."""
    os.chdir(BACKEND_DIR)
    from app.services.ai_service import AIService
    from app.services.rag_service import retrieve_context
    from app.services.speech_service import transcribe_audio_cloud

    results: list[tuple[str, str, str]] = []
    wav_bytes = make_test_wav_bytes()

    # 1. Chat fast-path greeting
    t0 = time.perf_counter()
    try:
        reply, _ = await AIService.generate_chat_response("Hi", language, "A2", prefer_local=False)
        results.append(("AIService.generate_chat_response ('Hi')", f"OK ({len(reply)} chars)", _fmt_ms((time.perf_counter() - t0) * 1000)))
    except Exception as exc:
        results.append(("AIService.generate_chat_response ('Hi')", f"ERR: {type(exc).__name__}", _fmt_ms((time.perf_counter() - t0) * 1000)))

    # 2. RAG Embedding + Vector search
    t0 = time.perf_counter()
    try:
        ctx = retrieve_context("present simple tense", language)
        results.append(("RAG retrieve_context (cold)", f"OK ({len(ctx)} chunks)", _fmt_ms((time.perf_counter() - t0) * 1000)))
    except Exception as exc:
        results.append(("RAG retrieve_context (cold)", f"ERR: {type(exc).__name__}", _fmt_ms((time.perf_counter() - t0) * 1000)))

    t0 = time.perf_counter()
    try:
        ctx2 = retrieve_context("present simple tense", language)
        results.append(("RAG retrieve_context (LRU cache hit)", f"OK ({len(ctx2)} chunks)", _fmt_ms((time.perf_counter() - t0) * 1000)))
    except Exception as exc:
        results.append(("RAG retrieve_context (LRU cache hit)", f"ERR: {type(exc).__name__}", _fmt_ms((time.perf_counter() - t0) * 1000)))

    # 3. Chat Stream (TTFT + Total)
    ttft_ms: float | None = None
    total_chars = 0
    stream_status = "OK"
    t0 = time.perf_counter()
    try:
        async for ev in AIService.stream_chat_response(
            "Give me one short English sentence about weather.",
            language,
            "A2",
            prefer_local=False,
        ):
            if ev.get("type") == "chunk":
                if ttft_ms is None:
                    ttft_ms = (time.perf_counter() - t0) * 1000
                total_chars += len(ev.get("delta", ""))
            elif ev.get("type") == "done":
                stream_status = f"OK ({len(ev.get('ai_response', ''))} chars)"
    except Exception as exc:
        stream_status = f"ERR: {type(exc).__name__}"
    stream_total_ms = (time.perf_counter() - t0) * 1000
    results.append(("AIService.stream_chat_response [TTFT]", stream_status, _fmt_ms(ttft_ms)))
    results.append(("AIService.stream_chat_response [TOTAL]", stream_status, _fmt_ms(stream_total_ms)))

    # 4. Cloud STT (Groq Whisper -> Gemini Audio)
    t0 = time.perf_counter()
    try:
        text = await transcribe_audio_cloud(wav_bytes, "en", filename="test.wav", content_type="audio/wav")
        results.append(("Cloud STT (transcribe_audio_cloud)", f"OK ({len(text)} chars)", _fmt_ms((time.perf_counter() - t0) * 1000)))
    except Exception as exc:
        results.append(("Cloud STT (transcribe_audio_cloud)", f"ERR: {type(exc).__name__}", _fmt_ms((time.perf_counter() - t0) * 1000)))

    # 5. Edge TTS
    t0 = time.perf_counter()
    try:
        import edge_tts

        comm = edge_tts.Communicate("Hello, let's practice speaking English today.", "en-GB-RyanNeural")
        audio_chunks = [c["data"] async for c in comm.stream() if c["type"] == "audio"]
        audio_bytes = b"".join(audio_chunks)
        results.append(("Edge TTS (Communicate.stream)", f"OK ({len(audio_bytes)} bytes)", _fmt_ms((time.perf_counter() - t0) * 1000)))
    except Exception as exc:
        results.append(("Edge TTS (Communicate.stream)", f"ERR: {type(exc).__name__}", _fmt_ms((time.perf_counter() - t0) * 1000)))

    _print_report("DIRECT SERVICE BENCHMARK (Backend/.env)", results)


def _print_report(title: str, rows: list[tuple[str, str, str]]) -> None:
    print(f"\n=== {title} ===")
    print(f"{'Bước đo':<42} | {'Trạng thái':<30} | {'Thời gian'}")
    print("-" * 96)
    for step, status_txt, duration in rows:
        print(f"{step:<42} | {status_txt:<30} | {duration}")
    print()


def main() -> None:
    parser = argparse.ArgumentParser(description="Đo độ trễ thực tế Chat AI, STT và TTS.")
    parser.add_argument("--base-url", default="http://127.0.0.1:8000", help="URL backend (local hoặc Render).")
    parser.add_argument("--email", default="", help="Email đăng nhập (chế độ HTTP).")
    parser.add_argument("--password", default="", help="Mật khẩu đăng nhập (chế độ HTTP).")
    parser.add_argument("--language", default="English", help="Ngôn ngữ luyện tập (English/Japanese/Vietnamese).")
    parser.add_argument("--direct", action="store_true", help="Đo trực tiếp các service từ Backend/.env.")
    args = parser.parse_args()

    if args.direct or not (args.email and args.password):
        if not args.direct:
            print("Chưa truyền --email/--password -> chạy chế độ --direct đo trực tiếp service từ Backend/.env.")
        asyncio.run(benchmark_direct(args.language))
    else:
        asyncio.run(benchmark_http(args.base_url, args.email, args.password, args.language))


if __name__ == "__main__":
    main()
