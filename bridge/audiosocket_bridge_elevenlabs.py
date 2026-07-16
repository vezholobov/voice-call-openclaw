#!/usr/bin/env python3
"""Asterisk app_audiosocket -> OpenAI Realtime text + ElevenLabs TTS bridge.

This is the v2 bridge for the OpenClaw Novofon voice-call stack.  The original
``audiosocket_bridge.py`` lets OpenAI Realtime do STT + dialog + voice output.
This version keeps OpenAI Realtime for low-latency Russian speech recognition
and dialog planning, but requests TEXT responses only and sends the assistant's
text to ElevenLabs for the actual male voice generation.

Flow per call:

    Asterisk AudioSocket PCM -> OpenAI Realtime input audio
    OpenAI Realtime text response -> ElevenLabs streaming TTS PCM
    ElevenLabs PCM -> AudioSocket PCM -> Asterisk/RTP

The OpenClaw plugin contract stays the same: it writes a session JSON keyed by
the AudioSocket UUID, and this bridge patches transcript/result into that file.
"""

from __future__ import annotations

import argparse
import asyncio
import base64
import fractions
import json
import logging
import os
import signal
import struct
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from pathlib import Path
from typing import Any, AsyncIterator

import numpy as np
import websockets
from scipy.signal import resample_poly

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
log = logging.getLogger("audiosocket-bridge-elevenlabs")

TYPE_TERMINATE = 0x00
TYPE_UUID = 0x01
TYPE_DTMF = 0x03
TYPE_ERROR = 0xFF
AUDIO_TYPES = set(range(0x10, 0x19))
AUDIO_TYPE_RATES = {
    0x10: 8000,
    0x11: 12000,
    0x12: 16000,
    0x13: 24000,
    0x14: 32000,
    0x15: 44100,
    0x16: 48000,
    0x17: 96000,
    0x18: 192000,
}
DEFAULT_AUDIO_TYPE = 0x10
DEFAULT_AUDIO_PAYLOAD_LEN = 320  # 20 ms of signed-linear 16-bit audio at 8 kHz.
DEFAULT_SESSION_DIR = "/home/user/.openclaw_bot_6_data/voice/novofon/sessions"
DEFAULT_REALTIME_MODEL = "gpt-realtime"
DEFAULT_ELEVENLABS_MODEL = "eleven_flash_v2_5"
# Verified with the user's free test key: this premade male voice works through
# the API.  Native Russian library voices return HTTP 402 on free keys; see docs
# and bridge/audiosocket_bridge.env.example for paid-plan Russian candidates.
DEFAULT_ELEVENLABS_VOICE_ID = "cjVigY5qzO86Huf0OWal"  # Eric - Smooth, Trustworthy
DEFAULT_ELEVENLABS_OUTPUT_FORMAT = "pcm_16000"
DEFAULT_ELEVENLABS_LANGUAGE_CODE = "ru"
OPENAI_RATE = 24000
ELEVENLABS_OUTPUT_RATES = {
    "pcm_16000": 16000,
    "pcm_22050": 22050,
    "pcm_24000": 24000,
    "pcm_44100": 44100,
}


def packet(msg_type: int, payload: bytes = b"") -> bytes:
    return struct.pack("!BH", msg_type, len(payload)) + payload


async def read_packet(reader: asyncio.StreamReader) -> tuple[int, bytes]:
    header = await reader.readexactly(3)
    msg_type, length = struct.unpack("!BH", header)
    payload = await reader.readexactly(length) if length else b""
    return msg_type, payload


def resample_pcm16(pcm16_le: bytes, src_rate: int, dst_rate: int) -> bytes:
    if src_rate == dst_rate or not pcm16_le:
        return pcm16_le
    samples = np.frombuffer(pcm16_le, dtype=np.int16)
    if samples.size == 0:
        return b""
    ratio = fractions.Fraction(dst_rate, src_rate).limit_denominator()
    out = resample_poly(samples, ratio.numerator, ratio.denominator)
    return np.clip(out, -32768, 32767).astype(np.int16).tobytes()


def chunk_bytes(data: bytes, size: int) -> list[bytes]:
    return [data[i : i + size] for i in range(0, len(data), size) if data[i : i + size]]


class SessionStore:
    def __init__(self, root: Path):
        self.root = root

    def path(self, call_id: str) -> Path:
        # UUID-only names prevent path traversal.
        uuid.UUID(call_id)
        return self.root / f"{call_id}.json"

    async def wait_for(self, call_id: str, timeout: float = 5.0) -> dict[str, Any]:
        path = self.path(call_id)
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            try:
                return json.loads(path.read_text(encoding="utf-8"))
            except FileNotFoundError:
                await asyncio.sleep(0.1)
        raise FileNotFoundError(f"session file not found for call {call_id}: {path}")

    async def patch(self, call_id: str, **changes: Any) -> None:
        path = self.path(call_id)
        path.parent.mkdir(parents=True, exist_ok=True)
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            data = {"callId": call_id, "createdAt": time.strftime("%Y-%m-%dT%H:%M:%SZ")}
        data.update(changes)
        data["updatedAt"] = time.strftime("%Y-%m-%dT%H:%M:%SZ")
        tmp = path.with_suffix(path.suffix + f".tmp-{os.getpid()}")
        tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        tmp.replace(path)

    async def read(self, call_id: str) -> dict[str, Any]:
        path = self.path(call_id)
        return json.loads(path.read_text(encoding="utf-8"))


class ElevenLabsTtsClient:
    """Tiny stdlib-only ElevenLabs streaming TTS client.

    The HTTP response is chunked.  A worker thread reads the chunks and forwards
    them into an asyncio queue so generated audio can start reaching Asterisk
    before the whole response is buffered.
    """

    def __init__(
        self,
        *,
        api_key: str,
        voice_id: str,
        model_id: str,
        output_format: str = DEFAULT_ELEVENLABS_OUTPUT_FORMAT,
        language_code: str = DEFAULT_ELEVENLABS_LANGUAGE_CODE,
        stability: float = 0.55,
        similarity_boost: float = 0.75,
        style: float = 0.0,
        use_speaker_boost: bool = False,
        timeout: float = 30.0,
        base_url: str = "https://api.elevenlabs.io",
    ) -> None:
        if output_format not in ELEVENLABS_OUTPUT_RATES:
            raise ValueError(
                f"unsupported ElevenLabs output_format={output_format!r}; "
                f"expected one of {', '.join(sorted(ELEVENLABS_OUTPUT_RATES))}"
            )
        self.api_key = api_key
        self.voice_id = voice_id
        self.model_id = model_id
        self.output_format = output_format
        self.language_code = language_code
        self.stability = stability
        self.similarity_boost = similarity_boost
        self.style = style
        self.use_speaker_boost = use_speaker_boost
        self.timeout = timeout
        self.base_url = base_url.rstrip("/")
        self.output_rate = ELEVENLABS_OUTPUT_RATES[output_format]

    def _request(self, text: str) -> urllib.request.Request:
        body = {
            "text": text,
            "model_id": self.model_id,
            "voice_settings": {
                "stability": self.stability,
                "similarity_boost": self.similarity_boost,
                "style": self.style,
                "use_speaker_boost": self.use_speaker_boost,
            },
            "apply_text_normalization": "auto",
        }
        # Flash/Turbo support language_code and benefit from explicit Russian.
        # Multilingual v2 ignores it; keeping the field null-free is harmless on
        # currently supported models.
        if self.language_code:
            body["language_code"] = self.language_code
        payload = json.dumps(body, ensure_ascii=False).encode("utf-8")
        voice_id = urllib.parse.quote(self.voice_id, safe="")
        query = urllib.parse.urlencode({"output_format": self.output_format})
        return urllib.request.Request(
            f"{self.base_url}/v1/text-to-speech/{voice_id}/stream?{query}",
            data=payload,
            headers={
                "xi-api-key": self.api_key,
                "Content-Type": "application/json",
                "Accept": "application/octet-stream",
            },
            method="POST",
        )

    async def stream_pcm(self, text: str) -> AsyncIterator[bytes]:
        loop = asyncio.get_running_loop()
        queue: asyncio.Queue[bytes | BaseException | object] = asyncio.Queue(maxsize=64)
        sentinel = object()
        stop = threading.Event()

        def put(item: bytes | BaseException | object) -> None:
            future = asyncio.run_coroutine_threadsafe(queue.put(item), loop)
            future.result(timeout=10)

        def worker() -> None:
            try:
                request = self._request(text)
                with urllib.request.urlopen(request, timeout=self.timeout) as response:
                    while not stop.is_set():
                        chunk = response.read(4096)
                        if not chunk:
                            break
                        put(chunk)
            except urllib.error.HTTPError as exc:
                try:
                    detail = exc.read().decode("utf-8", errors="replace")[:2000]
                except Exception:
                    detail = ""
                put(RuntimeError(f"ElevenLabs TTS HTTP {exc.code}: {detail}"))
            except BaseException as exc:  # noqa: BLE001 - forward to async caller.
                put(exc)
            finally:
                put(sentinel)

        task = asyncio.create_task(asyncio.to_thread(worker))
        try:
            while True:
                item = await queue.get()
                if item is sentinel:
                    break
                if isinstance(item, BaseException):
                    raise item
                yield item
        finally:
            stop.set()
            if task.done():
                await task
            else:
                task.cancel()


class TextRealtimeElevenLabsBridge:
    def __init__(
        self,
        *,
        call_id: str,
        session: dict[str, Any],
        audio_type: int,
        payload_len: int,
        writer: asyncio.StreamWriter,
        openai_api_key: str,
        realtime_model: str,
        tts_client: ElevenLabsTtsClient,
        store: SessionStore,
    ) -> None:
        self.call_id = call_id
        self.session = session
        self.audio_type = audio_type
        self.asterisk_rate = AUDIO_TYPE_RATES.get(audio_type, 8000)
        self.payload_len = payload_len
        self.writer = writer
        self.openai_api_key = openai_api_key
        self.realtime_model = realtime_model
        self.tts_client = tts_client
        self.store = store
        self.ws: Any | None = None
        self.out_q: asyncio.Queue[bytes | None] = asyncio.Queue(maxsize=200)
        self.closed = False
        self.failure_seen = False
        self.transcript: list[dict[str, str]] = list(session.get("transcript") or [])
        self.assistant_text_parts: list[str] = []
        self.current_tts_task: asyncio.Task[Any] | None = None
        self.realtime_response_active = False

    def instructions(self) -> str:
        base = self.session.get("instructions") or self.session.get("task") or "Веди деловой телефонный разговор."
        return (
            f"{base}\n\n"
            "Правила разговора:\n"
            "- говори по-русски, естественно и коротко;\n"
            "- выдавай только текст фразы, которую надо произнести вслух;\n"
            "- без markdown, JSON, ремарок, скобочных эмоций и внутренних комментариев;\n"
            "- слушай ответы собеседника и адаптируйся;\n"
            "- если нужное время/условие недоступно, предложи альтернативу;\n"
            "- не упоминай внутренние инструменты, OpenAI, ElevenLabs, Asterisk или OpenClaw;\n"
            "- после достижения результата вежливо заверши разговор."
        )

    async def connect(self) -> None:
        url = f"wss://api.openai.com/v1/realtime?model={self.realtime_model}"
        self.ws = await websockets.connect(
            url,
            additional_headers={
                "Authorization": f"Bearer {self.openai_api_key}",
            },
            ping_interval=20,
            ping_timeout=20,
            max_size=8 * 1024 * 1024,
        )
        await self.send(
            {
                "type": "session.update",
                "session": {
                    "type": "realtime",
                    "model": self.realtime_model,
                    "output_modalities": ["text"],
                    "instructions": self.instructions(),
                    "audio": {
                        "input": {
                            "format": {"type": "audio/pcm", "rate": OPENAI_RATE},
                            "transcription": {"model": "whisper-1", "language": self.session.get("language", "ru")},
                            "turn_detection": {
                                "type": "server_vad",
                                "threshold": 0.5,
                                "prefix_padding_ms": 300,
                                "silence_duration_ms": 500,
                            },
                        }
                    },
                },
            }
        )
        await self.send(
            {
                "type": "response.create",
                "response": {
                    "output_modalities": ["text"],
                    "instructions": f"{self.instructions()}\n\nНачни звонок: поздоровайся и сразу перейди к задаче.",
                },
            }
        )
        self.realtime_response_active = True
        await self.store.patch(self.call_id, status="active")
        log.info(
            "realtime-text + elevenlabs connected call=%s realtime_model=%s elevenlabs_model=%s voice_id=%s",
            self.call_id,
            self.realtime_model,
            self.tts_client.model_id,
            self.tts_client.voice_id,
        )

    async def send(self, event: dict[str, Any]) -> None:
        if self.ws is not None:
            await self.ws.send(json.dumps(event, ensure_ascii=False))

    async def send_audio_from_asterisk(self, payload: bytes) -> None:
        if self.ws is None or self.closed:
            return
        audio24 = resample_pcm16(payload, self.asterisk_rate, OPENAI_RATE)
        if not audio24:
            return
        await self.send(
            {
                "type": "input_audio_buffer.append",
                "audio": base64.b64encode(audio24).decode("ascii"),
            }
        )

    async def receive_realtime(self) -> None:
        assert self.ws is not None
        async for raw in self.ws:
            try:
                event = json.loads(raw)
            except Exception:
                log.warning("bad realtime json call=%s raw=%r", self.call_id, raw[:200])
                continue
            typ = event.get("type")
            if typ == "response.created":
                self.realtime_response_active = True
            elif typ == "input_audio_buffer.speech_started":
                await self._barge_in()
            elif typ == "conversation.item.input_audio_transcription.completed":
                text = str(event.get("transcript") or "").strip()
                if text:
                    self._append_transcript("callee", text)
            elif typ in ("response.output_text.delta", "response.text.delta"):
                self.realtime_response_active = True
                text = str(event.get("delta") or event.get("text") or "")
                if text:
                    self.assistant_text_parts.append(text)
            elif typ in ("response.output_text.done", "response.text.done", "response.output_text.completed"):
                buffered_text = self._consume_assistant_text_buffer()
                text = str(event.get("text") or event.get("transcript") or buffered_text).strip()
                if text:
                    self._start_tts(text)
                # In text-only Realtime mode, once the text part is done there is
                # nothing useful left to cancel on the OpenAI side. ElevenLabs TTS
                # is independent and is cancelled locally in _barge_in().
                self.realtime_response_active = False
            elif typ == "response.done":
                self.realtime_response_active = False
                text = self._consume_assistant_text_buffer()
                if text:
                    self._start_tts(text)
                await self._flush_session()
            elif typ == "error":
                err = event.get("error") or {}
                if err.get("code") == "response_cancel_not_active":
                    self.realtime_response_active = False
                    log.warning("ignored benign realtime cancel race call=%s event=%s", self.call_id, event)
                    continue
                self.failure_seen = True
                log.error("realtime error call=%s event=%s", self.call_id, event)
                await self.store.patch(self.call_id, status="failed", result={"success": False, "error": event})

    async def write_to_asterisk(self) -> None:
        interval = max(0.01, (self.payload_len // 2) / self.asterisk_rate)
        while not self.closed:
            payload = await self.out_q.get()
            if payload is None:
                return
            self.writer.write(packet(self.audio_type, payload))
            await self.writer.drain()
            await asyncio.sleep(interval)

    async def _barge_in(self) -> None:
        # Human started talking: stop queued/generated ElevenLabs audio.
        # Only ask Realtime to cancel when it is still producing text. In v2,
        # OpenAI text often finishes before ElevenLabs finishes speaking; sending
        # response.cancel during that TTS-only window causes the benign but noisy
        # response_cancel_not_active race.
        self._drain_output_queue()
        self.assistant_text_parts.clear()
        if self.current_tts_task and not self.current_tts_task.done():
            self.current_tts_task.cancel()
        if self.realtime_response_active:
            self.realtime_response_active = False
            await self.send({"type": "response.cancel"})

    def _drain_output_queue(self) -> None:
        try:
            while True:
                self.out_q.get_nowait()
        except asyncio.QueueEmpty:
            pass

    def _start_tts(self, text: str) -> None:
        text = self._clean_tts_text(text)
        if not text:
            return
        self._append_transcript("assistant", text)
        if self.current_tts_task and not self.current_tts_task.done():
            self.current_tts_task.cancel()
        self.current_tts_task = asyncio.create_task(self._run_tts(text))

    async def _run_tts(self, text: str) -> None:
        try:
            total = 0
            async for pcm in self.tts_client.stream_pcm(text):
                total += len(pcm)
                pcm_ast = resample_pcm16(pcm, self.tts_client.output_rate, self.asterisk_rate)
                for chunk in chunk_bytes(pcm_ast, self.payload_len):
                    if self.closed:
                        return
                    await self.out_q.put(chunk)
            log.info("elevenlabs tts call=%s chars=%d bytes=%d", self.call_id, len(text), total)
            await self._flush_session()
        except asyncio.CancelledError:
            log.info("elevenlabs tts cancelled call=%s", self.call_id)
            raise
        except Exception as exc:
            self.failure_seen = True
            log.exception("elevenlabs tts error call=%s: %s", self.call_id, exc)
            await self.store.patch(
                self.call_id,
                status="failed",
                transcript=self.transcript,
                result={"success": False, "error": f"ElevenLabs TTS failed: {exc}"},
            )

    @staticmethod
    def _clean_tts_text(text: str) -> str:
        # Keep this conservative: the LLM is instructed to output speech-only
        # text, but stripping common markdown prevents ElevenLabs from reading
        # formatting characters aloud.
        return " ".join(text.replace("*", "").replace("#", "").replace("`", "").split())

    def _append_transcript(self, speaker: str, text: str) -> None:
        log.info("transcript call=%s %s: %s", self.call_id, speaker, text)
        self.transcript.append({"speaker": speaker, "text": text, "at": time.strftime("%Y-%m-%dT%H:%M:%SZ")})

    def _consume_assistant_text_buffer(self) -> str:
        text = "".join(self.assistant_text_parts).strip()
        self.assistant_text_parts.clear()
        return text

    async def _flush_session(self) -> None:
        await self.store.patch(self.call_id, transcript=self.transcript)

    async def close(self, status: str = "completed", error: str | None = None) -> None:
        self.closed = True
        text = self._consume_assistant_text_buffer()
        if text:
            self._append_transcript("assistant", self._clean_tts_text(text))
        if self.current_tts_task and not self.current_tts_task.done():
            self.current_tts_task.cancel()
            try:
                await asyncio.wait_for(self.current_tts_task, timeout=1.0)
            except (asyncio.CancelledError, Exception):
                pass
        self._drain_output_queue()
        try:
            self.out_q.put_nowait(None)
        except asyncio.QueueFull:
            pass
        if self.ws is not None:
            try:
                await asyncio.wait_for(self.ws.close(), timeout=2.0)
            except Exception:
                pass
        final_status = "failed" if self.failure_seen and status == "completed" else status
        result = {"summary": "Звонок завершён; см. transcript.", "success": final_status == "completed"}
        if error:
            result["error"] = error
        await self.store.patch(self.call_id, status=final_status, transcript=self.transcript, result=result)


async def handle_client(reader: asyncio.StreamReader, writer: asyncio.StreamWriter, args: argparse.Namespace) -> None:
    peer = writer.get_extra_info("peername")
    log.info("new connection from %s", peer)
    call_id = "unknown"
    bridge: TextRealtimeElevenLabsBridge | None = None
    receiver_task: asyncio.Task[Any] | None = None
    writer_task: asyncio.Task[Any] | None = None
    close_completed = True
    store = SessionStore(Path(args.session_dir))

    try:
        first_type, first_payload = await read_packet(reader)
        if first_type != TYPE_UUID or len(first_payload) != 16:
            log.error("unexpected first packet type=0x%02x len=%d; expected UUID/16", first_type, len(first_payload))
            writer.write(packet(TYPE_ERROR, b"expected UUID packet"))
            await writer.drain()
            return
        call_id = str(uuid.UUID(bytes=first_payload))
        log.info("call UUID: %s", call_id)
        try:
            session = await store.wait_for(call_id, timeout=args.session_wait)
        except FileNotFoundError:
            fallback = {
                "callId": call_id,
                "instructions": (
                    "Ты голосовой агент, ведущий реальный телефонный разговор. "
                    "Не говори, что ты автоответчик. "
                    "Поздоровайся по имени, спроси удобно ли говорить, "
                    "и спроси, чем можешь помочь."
                ),
                "task": (
                    "Поздоровайся и узнай, чем можешь помочь собеседнику. "
                    "Если собеседник — компания, спроси часы работы и наличие услуги, "
                    "которую мог бы попросить вызывающий."
                ),
                "language": "ru",
                "createdAt": time.strftime("%Y-%m-%dT%H:%M:%SZ"),
                "fallback": True,
            }
            await store.patch(call_id, status="active", **fallback)
            session = await store.read(call_id)
            log.warning(
                "session file missing for call=%s; continuing with generic Russian greeting fallback",
                call_id,
            )
        await store.patch(call_id, status="active")

        openai_api_key = args.openai_api_key or os.getenv("OPENAI_API_KEY")
        if not openai_api_key:
            raise RuntimeError("OPENAI_API_KEY is required for STT/dialog in elevenlabs bridge")
        elevenlabs_api_key = args.elevenlabs_api_key or os.getenv("ELEVENLABS_API_KEY")
        if not elevenlabs_api_key:
            raise RuntimeError("ELEVENLABS_API_KEY is required for voice generation")

        tts_client = ElevenLabsTtsClient(
            api_key=elevenlabs_api_key,
            voice_id=args.elevenlabs_voice_id,
            model_id=args.elevenlabs_model,
            output_format=args.elevenlabs_output_format,
            language_code=args.elevenlabs_language_code,
        )
        bridge = TextRealtimeElevenLabsBridge(
            call_id=call_id,
            session=session,
            audio_type=DEFAULT_AUDIO_TYPE,
            payload_len=DEFAULT_AUDIO_PAYLOAD_LEN,
            writer=writer,
            openai_api_key=openai_api_key,
            realtime_model=args.realtime_model,
            tts_client=tts_client,
            store=store,
        )
        await bridge.connect()
        receiver_task = asyncio.create_task(bridge.receive_realtime())
        writer_task = asyncio.create_task(bridge.write_to_asterisk())

        frame_count = 0
        while True:
            msg_type, payload = await read_packet(reader)
            if msg_type == TYPE_TERMINATE:
                log.info("terminate from asterisk call=%s", call_id)
                break
            if msg_type == TYPE_DTMF:
                digit = payload.decode("ascii", errors="replace") if payload else ""
                log.info("DTMF call=%s digit=%r", call_id, digit)
                continue
            if msg_type == TYPE_ERROR:
                log.warning("error packet from asterisk call=%s payload=%r", call_id, payload)
                break
            if msg_type in AUDIO_TYPES:
                frame_count += 1
                if frame_count == 1:
                    rate = AUDIO_TYPE_RATES.get(msg_type, 8000)
                    samples = max(1, len(payload) // 2)
                    log.info(
                        "audio start call=%s type=0x%02x rate=%s payload=%d interval=%.3fs",
                        call_id,
                        msg_type,
                        rate,
                        len(payload),
                        samples / rate,
                    )
                    bridge.audio_type = msg_type
                    bridge.asterisk_rate = rate
                    bridge.payload_len = len(payload)
                if frame_count <= 3 or frame_count % 100 == 0:
                    log.info("audio frame call=%s #%d type=0x%02x len=%d", call_id, frame_count, msg_type, len(payload))
                await bridge.send_audio_from_asterisk(payload)
                continue
            log.warning("unknown packet call=%s type=0x%02x len=%d", call_id, msg_type, len(payload))
    except asyncio.IncompleteReadError:
        log.info("asterisk closed connection from %s", peer)
    except Exception as exc:
        close_completed = False
        log.exception("session error call=%s from %s: %s", call_id, peer, exc)
        if bridge:
            await bridge.close(status="failed", error=str(exc))
        else:
            try:
                await store.patch(call_id, status="failed", result={"success": False, "error": str(exc)})
            except Exception:
                pass
    finally:
        if bridge and close_completed:
            await bridge.close(status="completed")
        for task in (receiver_task, writer_task):
            if task:
                task.cancel()
        try:
            writer.close()
            await writer.wait_closed()
        except Exception:
            pass
        log.info("connection closed from %s", peer)


async def amain() -> None:
    parser = argparse.ArgumentParser(description="Asterisk AudioSocket bridge to OpenAI Realtime text + ElevenLabs TTS")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8090)
    parser.add_argument("--session-dir", default=os.getenv("NOVOFON_SESSION_DIR", DEFAULT_SESSION_DIR))
    parser.add_argument("--session-wait", type=float, default=5.0)
    parser.add_argument("--realtime-model", "--model", default=os.getenv("OPENAI_REALTIME_MODEL", DEFAULT_REALTIME_MODEL))
    parser.add_argument("--openai-api-key", default=None)
    parser.add_argument("--elevenlabs-api-key", default=None)
    parser.add_argument("--elevenlabs-model", default=os.getenv("ELEVENLABS_MODEL", DEFAULT_ELEVENLABS_MODEL))
    parser.add_argument("--elevenlabs-voice-id", default=os.getenv("ELEVENLABS_VOICE_ID", DEFAULT_ELEVENLABS_VOICE_ID))
    parser.add_argument("--elevenlabs-output-format", default=os.getenv("ELEVENLABS_OUTPUT_FORMAT", DEFAULT_ELEVENLABS_OUTPUT_FORMAT))
    parser.add_argument("--elevenlabs-language-code", default=os.getenv("ELEVENLABS_LANGUAGE_CODE", DEFAULT_ELEVENLABS_LANGUAGE_CODE))
    # Backward-compatible no-op for service files that still pass --voice.
    parser.add_argument("--voice", default=None, help=argparse.SUPPRESS)
    args = parser.parse_args()

    if not (args.openai_api_key or os.getenv("OPENAI_API_KEY")):
        log.warning("OPENAI_API_KEY is not set; calls will fail instead of pretending to converse")
    if not (args.elevenlabs_api_key or os.getenv("ELEVENLABS_API_KEY")):
        log.warning("ELEVENLABS_API_KEY is not set; calls will fail instead of pretending to generate voice")

    server = await asyncio.start_server(lambda r, w: handle_client(r, w, args), host=args.host, port=args.port)
    sockets = ", ".join(str(s.getsockname()) for s in server.sockets or [])
    log.info(
        "listening on %s session_dir=%s realtime_model=%s elevenlabs_model=%s voice_id=%s output=%s",
        sockets,
        args.session_dir,
        args.realtime_model,
        args.elevenlabs_model,
        args.elevenlabs_voice_id,
        args.elevenlabs_output_format,
    )

    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, stop.set)
        except NotImplementedError:
            pass

    async with server:
        await stop.wait()


if __name__ == "__main__":
    try:
        asyncio.run(amain())
    except KeyboardInterrupt:
        sys.exit(0)
