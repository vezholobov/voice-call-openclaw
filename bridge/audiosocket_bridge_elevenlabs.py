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
import re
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
DEFAULT_GENVOICE_WS_URL = "wss://api.genvoice.ru/v1/api/tts/stream"
DEFAULT_GENVOICE_VOICE_ID = "66cec8e5-c020-411a-996f-da7208baead1"  # Артём
DEFAULT_GENVOICE_OUTPUT_FORMAT = "pcm_8000"
DEFAULT_CONSULT_URL = "http://127.0.0.1:18776/voice/consult"
DEFAULT_CONSULT_TIMEOUT = 5.0
DEFAULT_BRIDGE_EVENT_TIMEOUT = 15.0
OPENAI_RATE = 24000
ELEVENLABS_OUTPUT_RATES = {
    "pcm_16000": 16000,
    "pcm_22050": 22050,
    "pcm_24000": 24000,
    "pcm_44100": 44100,
}


def clean_optional_text(value: str | None) -> str | None:
    if value is None:
        return None
    cleaned = value.strip()
    return cleaned or None


def _control_headers(**extra: str) -> dict[str, str]:
    headers = {"Accept": "application/json", **extra}
    token = clean_optional_text(os.getenv("NOVOFON_CONTROL_TOKEN"))
    if token:
        headers["Authorization"] = f"Bearer {token}"
    return headers


def _bridge_event_timeout() -> float:
    try:
        value = float(os.getenv("NOVOFON_BRIDGE_EVENT_TIMEOUT", str(DEFAULT_BRIDGE_EVENT_TIMEOUT)))
    except (TypeError, ValueError):
        value = DEFAULT_BRIDGE_EVENT_TIMEOUT
    return min(max(1.0, value), 60.0)


async def _post_consult_request(url: str, payload: dict[str, Any], *, timeout: float) -> dict[str, Any]:
    if not url:
        raise RuntimeError("consult URL is not configured")
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    request = urllib.request.Request(
        url,
        data=body,
        headers=_control_headers(**{"Content-Type": "application/json"}),
        method="POST",
    )

    def do_post() -> dict[str, Any]:
        try:
            with urllib.request.urlopen(request, timeout=float(timeout)) as response:
                status = getattr(response, "status", 200)
                raw = response.read()
        except urllib.error.HTTPError as exc:
            detail = exc.read().decode("utf-8", errors="replace")[:2000]
            raise RuntimeError(f"consult HTTP {exc.code}: {detail}") from exc
        except urllib.error.URLError as exc:
            raise RuntimeError(f"consult unreachable: {exc}") from exc
        if int(status) >= 400:
            raise RuntimeError(f"consult HTTP {status}: {raw.decode('utf-8', errors='replace')[:2000]}")
        try:
            parsed = json.loads(raw.decode("utf-8") or "{}")
        except (ValueError, UnicodeDecodeError) as exc:
            raise RuntimeError(f"consult returned malformed JSON: {exc}") from exc
        if not isinstance(parsed, dict):
            raise RuntimeError("consult returned non-object JSON")
        return parsed

    try:
        return await asyncio.wait_for(asyncio.to_thread(do_post), timeout=max(0.1, float(timeout) + 0.5))
    except asyncio.TimeoutError as exc:
        raise RuntimeError(f"consult request timed out after {timeout}s") from exc


def _normalise_duty_payload(payload: Any) -> dict[str, Any]:
    if not isinstance(payload, dict) or payload.get("active") is not True:
        return {}
    duty = payload.get("duty")
    if isinstance(duty, dict):
        result = dict(duty)
        result.setdefault("active", True)
        return result
    return dict(payload)


async def fetch_active_phone_duty(control_url: str, *, timeout: float = 5.0) -> dict[str, Any]:
    if not control_url:
        raise RuntimeError("phone duty control URL is not configured")

    def do_fetch() -> dict[str, Any]:
        request = urllib.request.Request(control_url, headers=_control_headers(), method="GET")
        try:
            with urllib.request.urlopen(request, timeout=float(timeout)) as response:
                raw = response.read()
        except urllib.error.HTTPError as exc:
            detail = exc.read().decode("utf-8", errors="replace")[:2000]
            raise RuntimeError(f"phone duty control HTTP {exc.code}: {detail}") from exc
        except urllib.error.URLError as exc:
            raise RuntimeError(f"phone duty control unreachable: {exc}") from exc
        try:
            parsed = json.loads(raw.decode("utf-8") or "{}")
        except (ValueError, UnicodeDecodeError) as exc:
            raise RuntimeError(f"phone duty control returned malformed JSON: {exc}") from exc
        return parsed if isinstance(parsed, dict) else {}

    try:
        payload = await asyncio.wait_for(asyncio.to_thread(do_fetch), timeout=max(0.1, float(timeout) + 0.5))
    except asyncio.TimeoutError as exc:
        raise RuntimeError(f"phone duty control timed out after {timeout}s") from exc
    duty = _normalise_duty_payload(payload)
    if not duty:
        raise RuntimeError("phone duty is disabled or returned an empty payload")
    return duty


async def handle_inbound_call(
    *,
    call_id: str,
    control_url: str,
    session_dir: Path,
    timeout: float = 5.0,
    caller: str | None = None,
) -> dict[str, Any]:
    duty = await fetch_active_phone_duty(control_url, timeout=timeout)
    resolved_caller = clean_optional_text(caller) or clean_optional_text(str(duty.get("caller") or "")) or "неизвестного номера"
    briefing = clean_optional_text(str(duty.get("briefing") or "")) or "Выяснить цель обращения без обещаний от имени владельца."
    first_message = "Здравствуйте, я личный ассистент Виталия. Чем могу помочь?"
    now = time.strftime("%Y-%m-%dT%H:%M:%SZ")
    session: dict[str, Any] = {
        "callId": call_id,
        "to": resolved_caller,
        "from": "",
        "task": (
            f"Прими входящий звонок от {resolved_caller} как личный ассистент Виталия. "
            f"Брифинг владельца: {briefing}"
        ),
        "instructions": (
            "Ты личный ассистент Виталия и принимаешь входящий звонок. "
            "Не называй себя голосовым, автоматическим или ИИ-ассистентом. "
            f"Сначала произнеси дословно: «{first_message}» Затем выслушай собеседника."
        ),
        "firstMessage": first_message,
        "status": "queued",
        "direction": "inbound",
        "caller": resolved_caller,
        "briefing": briefing,
        "consult": {"mode": "guarded"},
        "language": "ru",
        "createdAt": now,
        "updatedAt": now,
    }
    if duty.get("dutyId"):
        session["dutyId"] = str(duty["dutyId"])
    session_dir.mkdir(parents=True, exist_ok=True)
    path = session_dir / f"{call_id}.json"
    tmp = path.with_suffix(path.suffix + f".tmp-{os.getpid()}-{uuid.uuid4().hex}")
    tmp.write_text(json.dumps(session, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    tmp.replace(path)
    return session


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
        tts_client: Any,
        store: SessionStore,
        bridge_events_url: str | None = None,
        consult_url: str | None = None,
        consult_timeout: float = DEFAULT_CONSULT_TIMEOUT,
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
        self.bridge_events_url = clean_optional_text(bridge_events_url)
        self.consult_url = clean_optional_text(consult_url or os.getenv("NOVOFON_CONSULT_URL") or DEFAULT_CONSULT_URL)
        try:
            timeout = float(consult_timeout)
        except (TypeError, ValueError):
            timeout = DEFAULT_CONSULT_TIMEOUT
        self.consult_timeout = min(max(0.5, timeout), DEFAULT_CONSULT_TIMEOUT)
        self._consult_called = False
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
        consult_rule = ""
        if self._guarded_inbound():
            consult_rule = (
                "\n- если брифинга недостаточно для ответа по существу, можешь ровно один раз вызвать consult_openclaw;"
                " не называй собеседнику этот инструмент или внутренние данные;"
            )
        return (
            f"{base}\n\n"
            "Правила разговора:\n"
            "- говори по-русски, естественно и коротко;\n"
            "- не начинай каждый ответ словами «Понял», «Хорошо» или «Отлично» — сразу переходи к сути;\n"
            "- выдавай только текст фразы, которую надо произнести вслух;\n"
            "- без markdown, JSON, ремарок, скобочных эмоций и внутренних комментариев;\n"
            "- слушай ответы собеседника и адаптируйся;\n"
            "- если нужное время/условие недоступно, предложи альтернативу;\n"
            "- не упоминай внутренние инструменты, поставщиков моделей, Asterisk или OpenClaw;\n"
            "- не называй себя голосовым, автоматическим или ИИ-ассистентом;\n"
            "- после достижения результата вежливо заверши разговор."
            f"{consult_rule}"
        )

    def _guarded_inbound(self) -> bool:
        consult = self.session.get("consult")
        return (
            self.session.get("direction") == "inbound"
            and isinstance(consult, dict)
            and consult.get("mode") == "guarded"
        )

    def first_message(self) -> str | None:
        value = self.session.get("firstMessage")
        if isinstance(value, str) and value.strip():
            return value.strip()
        task = self.session.get("task") or self.session.get("instructions")
        if not isinstance(task, str):
            return None
        patterns = (
            r"(?:Здоровайся|Поздоровайся|Представься|Представляйся|Приветствие|Первая\s+реплика|Начни(?:\s+разговор)?)[^\n«]{0,140}«([^»]{8,320})»",
            r"(?:Здоровайся|Поздоровайся|Представься|Представляйся|Приветствие|Первая\s+реплика|Начни(?:\s+разговор)?)[^\n\"“]{0,140}[\"“]([^\"”]{8,320})[\"”]",
        )
        for pattern in patterns:
            match = re.search(pattern, task, flags=re.IGNORECASE)
            if match:
                message = re.sub(r"\s+", " ", match.group(1)).strip()
                return message or None
        return None

    def realtime_tools(self) -> list[dict[str, Any]]:
        if not self._guarded_inbound():
            return []
        return [
            {
                "type": "function",
                "name": "consult_openclaw",
                "description": (
                    "Один раз уточнить у владельца отсутствующий актуальный факт для входящего звонка. "
                    "Не использовать для рутинных вопросов или исходящих звонков."
                ),
                "parameters": {
                    "type": "object",
                    "additionalProperties": False,
                    "properties": {
                        "question": {"type": "string", "description": "Краткий конкретный вопрос владельцу."},
                    },
                    "required": ["question"],
                },
            }
        ]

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
                    "tools": self.realtime_tools(),
                    "tool_choice": "auto" if self._guarded_inbound() else "none",
                    "audio": {
                        "input": {
                            "format": {"type": "audio/pcm", "rate": OPENAI_RATE},
                            "transcription": {"model": "whisper-1", "language": self.session.get("language", "ru")},
                            "turn_detection": {
                                "type": "server_vad",
                                "threshold": 0.5,
                                "prefix_padding_ms": 300,
                                "silence_duration_ms": 300,
                            },
                        }
                    },
                },
            }
        )
        first_message = self.first_message()
        opening_instruction = (
            f"Произнеси дословно только эту первую реплику: «{first_message}». Не добавляй ничего."
            if first_message
            else f"{self.instructions()}\n\nНачни звонок первым и сразу перейди к текущей задаче без общей заготовки."
        )
        await self.send(
            {
                "type": "response.create",
                "response": {
                    "output_modalities": ["text"],
                    "instructions": opening_instruction,
                },
            }
        )
        self.realtime_response_active = True
        await self.store.patch(self.call_id, status="active")
        log.info(
            "realtime-text + streaming TTS connected call=%s realtime_model=%s tts_model=%s voice_id=%s",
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
            elif typ == "response.function_call_arguments.done":
                await self._handle_consult_function_call(event)
            elif typ == "response.output_item.done":
                item = event.get("item") if isinstance(event.get("item"), dict) else {}
                if item.get("type") == "function_call":
                    await self._handle_consult_function_call({**event, **item})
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

    async def _handle_consult_function_call(self, event: dict[str, Any]) -> None:
        name = str(event.get("name") or "")
        if name not in {"consult_openclaw", "openclaw_agent_consult"}:
            return
        call_id = str(event.get("call_id") or event.get("tool_call_id") or "").strip()
        if not call_id:
            log.warning("consult function call missing call_id call=%s", self.call_id)
            return
        try:
            raw_arguments = event.get("arguments") or "{}"
            arguments = raw_arguments if isinstance(raw_arguments, dict) else json.loads(str(raw_arguments))
            if not isinstance(arguments, dict):
                arguments = {}
        except (TypeError, ValueError):
            arguments = {}
        prompt = str(arguments.get("question") or arguments.get("prompt") or "").strip()

        status = "error"
        detail: str | None = None
        if not self._guarded_inbound():
            result: dict[str, Any] = {
                "ok": False,
                "error": "consult_not_allowed",
                "answer": "Консультация недоступна для этого звонка; продолжи без неё.",
            }
            detail = "not_inbound_guarded"
        elif self._consult_called:
            result = {
                "ok": False,
                "error": "consult_already_used",
                "answer": "Консультация уже использована; продолжи по полученному ответу или вежливо заверши разговор.",
            }
            detail = "already_used"
        elif not prompt:
            self._consult_called = True
            result = {
                "ok": False,
                "error": "empty_prompt",
                "answer": "Не удалось сформулировать вопрос; сообщи, что Виталий свяжется позже.",
            }
            detail = "empty_prompt"
        else:
            # Set before awaiting: concurrent function-call events can never issue two HTTP requests.
            self._consult_called = True
            try:
                result = await asyncio.wait_for(
                    _post_consult_request(
                        self.consult_url or "",
                        {"callId": self.call_id, "prompt": prompt},
                        timeout=self.consult_timeout,
                    ),
                    timeout=self.consult_timeout,
                )
                status = "success"
            except asyncio.TimeoutError as exc:
                detail = str(exc) or "timeout"
                status = "timeout"
                result = {
                    "ok": False,
                    "error": "consult_timeout",
                    "answer": "Консультация не успела ответить. Сообщи, что Виталий свяжется позже, и вежливо заверши разговор.",
                }
            except Exception as exc:
                detail = str(exc)
                result = {
                    "ok": False,
                    "error": "consult_unavailable",
                    "answer": "Консультация временно недоступна. Сообщи, что Виталий свяжется позже, и вежливо заверши разговор.",
                }

        await self.send(
            {
                "type": "conversation.item.create",
                "item": {
                    "type": "function_call_output",
                    "call_id": call_id,
                    "output": json.dumps(result, ensure_ascii=False),
                },
            }
        )
        await self.send(
            {
                "type": "response.create",
                "response": {
                    "output_modalities": ["text"],
                    "instructions": "Продолжи разговор естественно, кратко перескажи результат консультации и не упоминай внутренний инструмент.",
                },
            }
        )
        self.realtime_response_active = True
        await self._audit_consult(status=status, prompt=prompt, detail=detail, response=result)

    async def _audit_consult(
        self,
        *,
        status: str,
        prompt: str,
        detail: str | None,
        response: dict[str, Any],
    ) -> None:
        existing_raw = self.session.get("consult")
        existing: dict[str, Any] = dict(existing_raw) if isinstance(existing_raw, dict) else {}
        try:
            count = int(existing.get("count") or 0) + 1
        except (TypeError, ValueError):
            count = 1
        at = time.strftime("%Y-%m-%dT%H:%M:%SZ")
        consult = {
            **existing,
            "mode": existing.get("mode") or "guarded",
            "used": self._consult_called,
            "count": count,
            "lastStatus": status,
            "lastPrompt": prompt,
            "lastResult": response,
            "auditedAt": at,
        }
        if detail:
            consult["lastError"] = detail
        try:
            await self.store.patch(
                self.call_id,
                consult=consult,
                consultAudit={
                    "status": status,
                    "prompt": prompt,
                    "at": at,
                    **({"detail": detail} if detail else {}),
                },
            )
        except Exception as exc:
            log.warning("consult audit patch failed call=%s status=%s: %s", self.call_id, status, exc)
        self.session["consult"] = consult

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

    async def _post_bridge_event(self, payload: dict[str, Any]) -> None:
        if not self.bridge_events_url:
            return
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        request = urllib.request.Request(
            self.bridge_events_url,
            data=body,
            headers=_control_headers(**{"Content-Type": "application/json"}),
            method="POST",
        )

        def post() -> None:
            with urllib.request.urlopen(request, timeout=_bridge_event_timeout()) as response:
                raw = response.read()
                status = getattr(response, "status", 200)
                if int(status) >= 400:
                    raise RuntimeError(f"bridge event HTTP {status}: {raw.decode('utf-8', errors='replace')[:1000]}")

        try:
            await asyncio.to_thread(post)
            log.info("posted bridge completion event call=%s", self.call_id)
        except Exception as exc:
            # Best effort: the plugin's durable watcher also polls terminal session files.
            log.warning("failed to post bridge completion event call=%s: %s", self.call_id, exc)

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
        await self._post_bridge_event(
            {
                "type": "call.completed" if final_status == "completed" else "call.failed",
                "callId": self.call_id,
                "status": final_status,
                "result": result,
                "transcript": self.transcript,
                "updatedAt": time.strftime("%Y-%m-%dT%H:%M:%SZ"),
            }
        )


class TextRealtimeGenVoiceBridge(TextRealtimeElevenLabsBridge):
    """OpenAI Realtime text dialog with incremental GenVoice WebSocket TTS."""

    def __init__(self, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self.genvoice_audio_task: asyncio.Task[Any] | None = None
        self._genvoice_utterance_started = False
        self._genvoice_utterance_finished = False

    async def connect(self) -> None:
        await self.tts_client.connect()
        try:
            await super().connect()
        except Exception:
            await self.tts_client.close()
            raise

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
                    await self._send_genvoice_text_delta(text)
            elif typ in ("response.output_text.done", "response.text.done", "response.output_text.completed"):
                await self._finish_genvoice_utterance(event)
                self.realtime_response_active = False
            elif typ == "response.function_call_arguments.done":
                await self._handle_consult_function_call(event)
            elif typ == "response.output_item.done":
                item = event.get("item") if isinstance(event.get("item"), dict) else {}
                if item.get("type") == "function_call":
                    await self._handle_consult_function_call({**event, **item})
            elif typ == "response.done":
                self.realtime_response_active = False
                if self._genvoice_utterance_started and not self._genvoice_utterance_finished:
                    await self._finish_genvoice_utterance(event)
                await self._flush_session()
            elif typ == "error":
                err = event.get("error") or {}
                if err.get("code") == "response_cancel_not_active":
                    self.realtime_response_active = False
                    log.warning("ignored benign realtime cancel race call=%s", self.call_id)
                    continue
                self.failure_seen = True
                log.error("realtime error call=%s event=%s", self.call_id, event)
                await self.store.patch(self.call_id, status="failed", result={"success": False, "error": event})

    async def _send_genvoice_text_delta(self, text: str) -> None:
        if not self._genvoice_utterance_started:
            if self.genvoice_audio_task and not self.genvoice_audio_task.done():
                await asyncio.wait_for(self.genvoice_audio_task, timeout=1.0)
            await self.tts_client.start_utterance()
            self._genvoice_utterance_started = True
            self._genvoice_utterance_finished = False
            self.genvoice_audio_task = asyncio.create_task(self._pump_genvoice_audio())
        self.assistant_text_parts.append(text)
        await self.tts_client.send_text_delta(text)

    async def _finish_genvoice_utterance(self, event: dict[str, Any]) -> None:
        buffered = "".join(self.assistant_text_parts).strip()
        event_text = str(event.get("text") or event.get("transcript") or "").strip()
        final_text = self._clean_tts_text(event_text or buffered)
        if not self._genvoice_utterance_started and final_text:
            await self._send_genvoice_text_delta(final_text)
        if self._genvoice_utterance_started and not self._genvoice_utterance_finished:
            await self.tts_client.finish_utterance()
            self._genvoice_utterance_finished = True
        self.assistant_text_parts.clear()
        if final_text:
            self._append_transcript("assistant", final_text)

    async def _pump_genvoice_audio(self) -> None:
        total = 0
        try:
            async for pcm in self.tts_client.audio_chunks():
                total += len(pcm)
                pcm_ast = resample_pcm16(pcm, self.tts_client.output_rate, self.asterisk_rate)
                for chunk in chunk_bytes(pcm_ast, self.payload_len):
                    if self.closed:
                        return
                    await self.out_q.put(chunk)
            log.info("genvoice tts call=%s bytes=%d", self.call_id, total)
            await self._flush_session()
            self._genvoice_utterance_started = False
            self._genvoice_utterance_finished = False
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            self.failure_seen = True
            log.exception("genvoice tts error call=%s: %s", self.call_id, exc)
            await self.store.patch(
                self.call_id,
                status="failed",
                transcript=self.transcript,
                result={"success": False, "error": f"GenVoice TTS failed: {exc}"},
            )

    async def _barge_in(self) -> None:
        self._drain_output_queue()
        self.assistant_text_parts.clear()
        if self.tts_client.generation_active:
            try:
                await self.tts_client.interrupt()
            except Exception as exc:
                self.failure_seen = True
                log.warning("genvoice interrupt failed call=%s: %s", self.call_id, exc)
        if self.genvoice_audio_task and not self.genvoice_audio_task.done():
            try:
                await asyncio.wait_for(self.genvoice_audio_task, timeout=1.0)
            except asyncio.TimeoutError:
                self.genvoice_audio_task.cancel()
        self._genvoice_utterance_started = False
        self._genvoice_utterance_finished = True
        if self.realtime_response_active:
            self.realtime_response_active = False
            await self.send({"type": "response.cancel"})

    async def close(self, status: str = "completed", error: str | None = None) -> None:
        if self.genvoice_audio_task and not self.genvoice_audio_task.done():
            try:
                if self.tts_client.generation_active:
                    await self.tts_client.interrupt()
                await asyncio.wait_for(self.genvoice_audio_task, timeout=1.0)
            except Exception:
                self.genvoice_audio_task.cancel()
        try:
            await self.tts_client.close()
        finally:
            await super().close(status=status, error=error)


def make_genvoice_client(args: argparse.Namespace) -> Any:
    try:
        from genvoice_realtime_tts import GenVoiceRealtimeTtsClient
    except ImportError:
        from bridge.genvoice_realtime_tts import GenVoiceRealtimeTtsClient

    api_key = getattr(args, "genvoice_api_key", None) or os.getenv("GENVOICE_API_KEY")
    if not api_key:
        raise RuntimeError("GENVOICE_API_KEY is required for GenVoice TTS")
    return GenVoiceRealtimeTtsClient(
        api_key=api_key,
        voice_id=getattr(args, "genvoice_voice_id", DEFAULT_GENVOICE_VOICE_ID),
        ws_url=getattr(args, "genvoice_ws_url", DEFAULT_GENVOICE_WS_URL),
        output_format=getattr(args, "genvoice_output_format", DEFAULT_GENVOICE_OUTPUT_FORMAT),
        speed=float(getattr(args, "genvoice_speed", 1.0)),
        inactivity_timeout=int(getattr(args, "genvoice_inactivity_timeout", 180)),
        first_chunk_threshold=int(getattr(args, "genvoice_first_chunk_threshold", 50)),
        subsequent_chunk_threshold=int(getattr(args, "genvoice_subsequent_chunk_threshold", 80)),
    )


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
            phone_duty_url = clean_optional_text(getattr(args, "phone_duty_url", ""))
            if not phone_duty_url:
                log.error("session missing call=%s and phone duty is not configured; failing closed", call_id)
                writer.write(packet(TYPE_ERROR, b"session missing; phone duty not configured"))
                await writer.drain()
                await store.patch(
                    call_id,
                    status="failed",
                    result={"success": False, "error": "session_missing_no_phone_duty"},
                )
                return
            try:
                session = await handle_inbound_call(
                    call_id=call_id,
                    control_url=phone_duty_url,
                    session_dir=Path(args.session_dir),
                    timeout=float(getattr(args, "phone_duty_timeout", 5.0) or 5.0),
                )
            except Exception as exc:
                log.error("inbound phone duty unavailable call=%s: %s", call_id, exc)
                writer.write(packet(TYPE_ERROR, b"inbound duty unavailable"))
                await writer.drain()
                await store.patch(
                    call_id,
                    status="failed",
                    result={"success": False, "error": f"phone_duty_unavailable: {exc}"},
                )
                return
            log.info("inbound session created from active phone duty call=%s", call_id)
        await store.patch(call_id, status="active")

        openai_api_key = args.openai_api_key or os.getenv("OPENAI_API_KEY")
        if not openai_api_key:
            raise RuntimeError("OPENAI_API_KEY is required for STT/dialog in text TTS bridge")
        tts_provider = str(getattr(args, "tts_provider", "elevenlabs") or "elevenlabs").strip().lower()
        if tts_provider == "genvoice":
            tts_client = make_genvoice_client(args)
            bridge_class = TextRealtimeGenVoiceBridge
        elif tts_provider == "elevenlabs":
            elevenlabs_api_key = args.elevenlabs_api_key or os.getenv("ELEVENLABS_API_KEY")
            if not elevenlabs_api_key:
                raise RuntimeError("ELEVENLABS_API_KEY is required for ElevenLabs TTS")
            tts_client = ElevenLabsTtsClient(
                api_key=elevenlabs_api_key,
                voice_id=args.elevenlabs_voice_id,
                model_id=args.elevenlabs_model,
                output_format=args.elevenlabs_output_format,
                language_code=args.elevenlabs_language_code,
            )
            bridge_class = TextRealtimeElevenLabsBridge
        else:
            raise RuntimeError(f"unsupported TTS_PROVIDER={tts_provider!r}")
        bridge = bridge_class(
            call_id=call_id,
            session=session,
            audio_type=DEFAULT_AUDIO_TYPE,
            payload_len=DEFAULT_AUDIO_PAYLOAD_LEN,
            writer=writer,
            openai_api_key=openai_api_key,
            realtime_model=args.realtime_model,
            tts_client=tts_client,
            store=store,
            bridge_events_url=getattr(args, "bridge_events_url", None) or os.getenv("NOVOFON_BRIDGE_EVENTS_URL"),
            consult_url=getattr(args, "consult_url", None) or os.getenv("NOVOFON_CONSULT_URL") or DEFAULT_CONSULT_URL,
            consult_timeout=float(getattr(args, "consult_timeout", DEFAULT_CONSULT_TIMEOUT) or DEFAULT_CONSULT_TIMEOUT),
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
    parser = argparse.ArgumentParser(description="Asterisk AudioSocket bridge to OpenAI Realtime text + selectable streaming TTS")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8090)
    parser.add_argument("--session-dir", default=os.getenv("NOVOFON_SESSION_DIR", DEFAULT_SESSION_DIR))
    parser.add_argument("--session-wait", type=float, default=5.0)
    parser.add_argument("--realtime-model", "--model", default=os.getenv("OPENAI_REALTIME_MODEL", DEFAULT_REALTIME_MODEL))
    parser.add_argument("--openai-api-key", default=None)
    parser.add_argument("--tts-provider", choices=("elevenlabs", "genvoice"), default=os.getenv("TTS_PROVIDER", "elevenlabs").lower())
    parser.add_argument("--elevenlabs-api-key", default=None)
    parser.add_argument("--elevenlabs-model", default=os.getenv("ELEVENLABS_MODEL", DEFAULT_ELEVENLABS_MODEL))
    parser.add_argument("--elevenlabs-voice-id", default=os.getenv("ELEVENLABS_VOICE_ID", DEFAULT_ELEVENLABS_VOICE_ID))
    parser.add_argument("--elevenlabs-output-format", default=os.getenv("ELEVENLABS_OUTPUT_FORMAT", DEFAULT_ELEVENLABS_OUTPUT_FORMAT))
    parser.add_argument("--elevenlabs-language-code", default=os.getenv("ELEVENLABS_LANGUAGE_CODE", DEFAULT_ELEVENLABS_LANGUAGE_CODE))
    parser.add_argument("--genvoice-api-key", default=None)
    parser.add_argument("--genvoice-ws-url", default=os.getenv("GENVOICE_WS_URL", DEFAULT_GENVOICE_WS_URL))
    parser.add_argument("--genvoice-voice-id", default=os.getenv("GENVOICE_VOICE_ID", DEFAULT_GENVOICE_VOICE_ID))
    parser.add_argument("--genvoice-output-format", default=os.getenv("GENVOICE_OUTPUT_FORMAT", DEFAULT_GENVOICE_OUTPUT_FORMAT))
    parser.add_argument("--genvoice-speed", type=float, default=float(os.getenv("GENVOICE_SPEED") or 1.0))
    parser.add_argument("--genvoice-inactivity-timeout", type=int, default=int(os.getenv("GENVOICE_INACTIVITY_TIMEOUT") or 180))
    parser.add_argument("--genvoice-first-chunk-threshold", type=int, default=int(os.getenv("GENVOICE_FIRST_CHUNK_THRESHOLD") or 50))
    parser.add_argument("--genvoice-subsequent-chunk-threshold", type=int, default=int(os.getenv("GENVOICE_SUBSEQUENT_CHUNK_THRESHOLD") or 80))
    parser.add_argument("--bridge-events-url", default=os.getenv("NOVOFON_BRIDGE_EVENTS_URL", ""))
    parser.add_argument("--phone-duty-url", default=os.getenv("NOVOFON_PHONE_DUTY_URL", ""))
    parser.add_argument("--phone-duty-timeout", type=float, default=float(os.getenv("NOVOFON_PHONE_DUTY_TIMEOUT") or 5.0))
    parser.add_argument("--consult-url", default=os.getenv("NOVOFON_CONSULT_URL", DEFAULT_CONSULT_URL))
    parser.add_argument("--consult-timeout", type=float, default=float(os.getenv("NOVOFON_CONSULT_TIMEOUT") or DEFAULT_CONSULT_TIMEOUT))
    # Backward-compatible no-op for service files that still pass --voice.
    parser.add_argument("--voice", default=None, help=argparse.SUPPRESS)
    args = parser.parse_args()

    if not (args.openai_api_key or os.getenv("OPENAI_API_KEY")):
        log.warning("OPENAI_API_KEY is not set; calls will fail instead of pretending to converse")
    if args.tts_provider == "elevenlabs" and not (args.elevenlabs_api_key or os.getenv("ELEVENLABS_API_KEY")):
        log.warning("ELEVENLABS_API_KEY is not set; ElevenLabs calls will fail")
    if args.tts_provider == "genvoice" and not (args.genvoice_api_key or os.getenv("GENVOICE_API_KEY")):
        log.warning("GENVOICE_API_KEY is not set; GenVoice calls will fail")

    server = await asyncio.start_server(lambda r, w: handle_client(r, w, args), host=args.host, port=args.port)
    sockets = ", ".join(str(s.getsockname()) for s in server.sockets or [])
    provider_voice = args.genvoice_voice_id if args.tts_provider == "genvoice" else args.elevenlabs_voice_id
    provider_output = args.genvoice_output_format if args.tts_provider == "genvoice" else args.elevenlabs_output_format
    log.info(
        "listening on %s session_dir=%s realtime_model=%s tts_provider=%s voice_id=%s output=%s",
        sockets,
        args.session_dir,
        args.realtime_model,
        args.tts_provider,
        provider_voice,
        provider_output,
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
