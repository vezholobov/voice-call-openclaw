#!/usr/bin/env python3
"""Asterisk app_audiosocket -> ElevenLabs Conversational AI Agent bridge.

This is the v2.7 bridge for the OpenClaw Novofon voice-call stack. Unlike
``audiosocket_bridge_elevenlabs.py`` (v2), this variant removes OpenAI from the
in-call media path completely:

    Asterisk AudioSocket PCM -> ElevenLabs Conversational AI Agent
    ElevenLabs Agent (ASR + LLM + TTS) -> AudioSocket PCM -> Asterisk/RTP

It requires a pre-created ElevenLabs Agent ID. Configure that agent in the
ElevenLabs web UI; by default this bridge does not override the agent's LLM,
voice, language, prompt, temperature, or TTS tuning. Per-call OpenClaw tasks are
sent as dynamic variables plus a non-interrupting ``contextual_update``. Runtime
overrides remain possible only when explicit env/CLI values are supplied for a
one-off experiment.
"""

from __future__ import annotations

import argparse
import asyncio
import base64
import fractions
import json
import logging
import math
import os
import re
import signal
import struct
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from pathlib import Path
from typing import Any

from websockets.exceptions import ConnectionClosedOK

import numpy as np
import websockets
from scipy.signal import resample_poly

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
log = logging.getLogger("audiosocket-bridge-elevenlabs-agent")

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
DEFAULT_AGENT_LLM = "qwen3-4b"
DEFAULT_LANGUAGE = "ru"
DEFAULT_INPUT_FORMAT = "pcm_16000"
DEFAULT_OUTPUT_FORMAT = "pcm_16000"
DEFAULT_AGENT_TEMPERATURE = 0.8
DEFAULT_TTS_STABILITY = 0.35
DEFAULT_TTS_SIMILARITY_BOOST = 0.9
DEFAULT_TTS_SPEED = 1.05
# Same free-key fallback as v2. Native Russian library voices need paid API access.
DEFAULT_VOICE_ID = "cjVigY5qzO86Huf0OWal"
CONVAI_WS_URL = "wss://api.elevenlabs.io/v1/convai/conversation"
CONVAI_SIGNED_URL_ENDPOINT = "https://api.elevenlabs.io/v1/convai/conversation/get-signed-url"
CONVAI_AGENT_ENDPOINT = "https://api.elevenlabs.io/v1/convai/agents"
ELEVENLABS_AUDIO_RATES = {
    "pcm_8000": 8000,
    "pcm_16000": 16000,
    "pcm_22050": 22050,
    "pcm_24000": 24000,
    "pcm_44100": 44100,
    "pcm_48000": 48000,
    "ulaw_8000": 8000,
}


def clean_optional_text(value: str | None) -> str | None:
    if value is None:
        return None
    value = value.strip()
    return value or None


async def ensure_elevenlabs_tool_attached(*, agent_id: str, api_key: str, tool_id: str) -> bool:
    """Attach a runtime-selected tool to the base agent when it is missing."""
    def reconcile() -> bool:
        url = f"{CONVAI_AGENT_ENDPOINT}/{urllib.parse.quote(agent_id, safe='')}"
        headers = {"xi-api-key": api_key, "accept": "application/json"}
        try:
            with urllib.request.urlopen(urllib.request.Request(url, headers=headers), timeout=20) as response:
                current = json.loads(response.read().decode("utf-8"))
            prompt = (((current.get("conversation_config") or {}).get("agent") or {}).get("prompt") or {})
            attached = [str(value) for value in (prompt.get("tool_ids") or []) if value]
            if tool_id in attached:
                return False
            body = json.dumps(
                {"conversation_config": {"agent": {"prompt": {"tool_ids": [*attached, tool_id]}}}},
                ensure_ascii=False,
            ).encode("utf-8")
            request = urllib.request.Request(
                url, data=body, method="PATCH",
                headers={**headers, "content-type": "application/json"},
            )
            with urllib.request.urlopen(request, timeout=20) as response:
                updated = json.loads(response.read().decode("utf-8"))
            updated_ids = (((updated.get("conversation_config") or {}).get("agent") or {}).get("prompt") or {}).get("tool_ids") or []
            if tool_id not in updated_ids:
                raise RuntimeError("ElevenLabs agent update did not attach configured consult tool")
            log.warning("self-healed ElevenLabs consult tool attachment agent_id=%s tool_id=%s", agent_id, tool_id)
            return True
        except urllib.error.HTTPError as exc:
            detail = exc.read().decode("utf-8", errors="replace")[:2000]
            raise RuntimeError(f"ElevenLabs agent tool reconcile HTTP {exc.code}: {detail}") from exc

    return await asyncio.to_thread(reconcile)


def optional_env_float(name: str, *, min_value: float | None = None, max_value: float | None = None) -> float | None:
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return None
    try:
        value = float(raw)
    except ValueError:
        log.warning("invalid float env %s=%r; ignoring override", name, raw)
        return None
    if min_value is not None and value < min_value:
        log.warning("env %s=%.3f below %.3f; using %.3f", name, value, min_value, min_value)
        return min_value
    if max_value is not None and value > max_value:
        log.warning("env %s=%.3f above %.3f; using %.3f", name, value, max_value, max_value)
        return max_value
    return value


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


def decode_ulaw_to_pcm16(ulaw: bytes) -> bytes:
    """Decode G.711 u-law bytes to little-endian signed 16-bit PCM.

    Avoids ``audioop`` so the bridge stays compatible with newer Python builds.
    """
    out = bytearray()
    for byte in ulaw:
        u = (~byte) & 0xFF
        sign = u & 0x80
        exponent = (u >> 4) & 0x07
        mantissa = u & 0x0F
        sample = ((mantissa << 3) + 0x84) << exponent
        sample -= 0x84
        if sign:
            sample = -sample
        out.extend(int(sample).to_bytes(2, "little", signed=True))
    return bytes(out)


def encode_pcm16_to_ulaw(pcm16_le: bytes) -> bytes:
    """Encode little-endian signed 16-bit PCM to G.711 u-law bytes."""
    samples = np.frombuffer(pcm16_le, dtype=np.int16)
    out = bytearray()
    bias = 0x84
    clip = 32635
    for raw in samples:
        sample = int(raw)
        sign = 0x80 if sample < 0 else 0
        if sample < 0:
            sample = -sample
        sample = min(sample, clip) + bias
        exponent = 7
        mask = 0x4000
        while exponent > 0 and not (sample & mask):
            exponent -= 1
            mask >>= 1
        mantissa = (sample >> (exponent + 3)) & 0x0F
        out.append((~(sign | (exponent << 4) | mantissa)) & 0xFF)
    return bytes(out)


def audio_format_rate(fmt: str) -> int:
    try:
        return ELEVENLABS_AUDIO_RATES[fmt]
    except KeyError as exc:
        raise ValueError(f"unsupported ElevenLabs audio format: {fmt}") from exc


def pcm16_to_format(pcm16_le: bytes, src_rate: int, fmt: str) -> bytes:
    rate = audio_format_rate(fmt)
    pcm = resample_pcm16(pcm16_le, src_rate, rate)
    if fmt == "ulaw_8000":
        return encode_pcm16_to_ulaw(pcm)
    if fmt.startswith("pcm_"):
        return pcm
    raise ValueError(f"unsupported ElevenLabs input audio format: {fmt}")


def format_to_pcm16(data: bytes, fmt: str) -> tuple[bytes, int]:
    rate = audio_format_rate(fmt)
    if fmt == "ulaw_8000":
        return decode_ulaw_to_pcm16(data), rate
    if fmt.startswith("pcm_"):
        return data, rate
    raise ValueError(f"unsupported ElevenLabs output audio format: {fmt}")


class SessionStore:
    def __init__(self, root: Path):
        self.root = root

    def path(self, call_id: str) -> Path:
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
        return json.loads(self.path(call_id).read_text(encoding="utf-8"))


# --------------------------------------------------------------------------- #
# Inbound phone-duty / consult helpers (module-level, async).
#
# Fail-closed semantics: any control-plane error (HTTP / timeout / disabled /
# malformed payload) raises RuntimeError so the caller never instantiates an
# ElevenLabsAgentBridge on a half-baked duty.  Plugin contract is the
# {active, duty:{...}} shape returned by GET /voice/phone-duty; we also accept
# the flat shape used in unit tests (e.g. {active:true, briefing, caller,...})
# and normalise it to a single active-duty dict.
# --------------------------------------------------------------------------- #

DEFAULT_PHONE_DUTY_URL = "http://127.0.0.1:18776/voice/phone-duty"
DEFAULT_CONSULT_URL = "http://127.0.0.1:18776/voice/consult"
DEFAULT_CONSULT_TIMEOUT = 5.0
ASSISTANT_IDENTITY_PHRASE = "личный ассистент"
CONSULT_TOOL_NAMES = {"consult_openclaw", "openclaw_agent_consult"}


def _control_headers(**extra: str) -> dict[str, str]:
    """Build authenticated loopback control-plane headers without logging the token."""
    headers = {"Accept": "application/json", **extra}
    token = clean_optional_text(os.getenv("NOVOFON_CONTROL_TOKEN"))
    if token:
        headers["Authorization"] = f"Bearer {token}"
    return headers


def _normalise_duty_payload(payload: Any) -> dict[str, Any]:
    """Reduce {active,duty:{...}} or flat {active:true,...} to one active-duty dict.

    Returns the inner duty fields flattened when the plugin envelope is used.
    Empty / non-active payloads yield an empty dict so callers fail closed.
    """
    if not isinstance(payload, dict):
        return {}
    if payload.get("active") is not True:
        return {}
    duty = payload.get("duty")
    if isinstance(duty, dict):
        merged = dict(duty)
        merged.setdefault("active", True)
        return merged
    return dict(payload)


async def fetch_active_phone_duty(control_url: str, *, timeout: float = 5.0) -> dict[str, Any]:
    """GET the control-plane duty URL and return the normalised active duty.

    urllib blocking work runs on a thread; the whole call is wrapped in
    ``asyncio.wait_for`` so the bridge never hangs on a dead plugin endpoint.
    HTTPError / URLError / timeouts / malformed JSON / disabled duty all raise
    ``RuntimeError`` so ``handle_inbound_call`` can fail closed.
    """
    if not control_url:
        raise RuntimeError("phone duty control URL is not configured")

    def _do_fetch() -> dict[str, Any]:
        request = urllib.request.Request(
            control_url,
            headers=_control_headers(),
            method="GET",
        )
        try:
            with urllib.request.urlopen(request, timeout=float(timeout)) as response:
                raw = response.read()
        except urllib.error.HTTPError as exc:
            detail = exc.read().decode("utf-8", errors="replace")[:2000]
            raise RuntimeError(
                f"phone duty control HTTP {exc.code}: {detail}"
            ) from exc
        except urllib.error.URLError as exc:
            raise RuntimeError(f"phone duty control unreachable: {exc}") from exc
        try:
            return json.loads(raw.decode("utf-8") or "{}")
        except (ValueError, UnicodeDecodeError) as exc:
            raise RuntimeError(f"phone duty control returned malformed JSON: {exc}") from exc

    try:
        payload = await asyncio.wait_for(asyncio.to_thread(_do_fetch), timeout=max(0.1, float(timeout) + 0.5))
    except asyncio.TimeoutError as exc:
        raise RuntimeError(f"phone duty control timed out after {timeout}s") from exc
    duty = _normalise_duty_payload(payload)
    if not duty:
        raise RuntimeError("phone duty is disabled or returned an empty payload")
    return duty


async def _post_consult_request(url: str, payload: dict[str, Any], *, timeout: float) -> dict[str, Any]:
    """POST JSON to the plugin consult endpoint with a hard HTTP timeout.

    urllib blocking work runs on a thread; the whole call is wrapped in
    ``asyncio.wait_for`` for a belt-and-braces hard cap.  Non-2xx responses,
    malformed JSON, and transport errors all raise ``RuntimeError`` so the
    caller can fall back to a safe Russian error message without sending
    half-truths to ElevenLabs.
    """
    if not url:
        raise RuntimeError("consult URL is not configured")
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    request = urllib.request.Request(
        url,
        data=body,
        headers=_control_headers(**{"Content-Type": "application/json"}),
        method="POST",
    )

    def _do_post() -> dict[str, Any]:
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
        return await asyncio.wait_for(asyncio.to_thread(_do_post), timeout=max(0.1, float(timeout) + 0.5))
    except asyncio.TimeoutError as exc:
        raise RuntimeError(f"consult request timed out after {timeout}s") from exc


async def handle_inbound_call(
    *,
    call_id: str,
    control_url: str,
    session_dir: Path,
    timeout: float = 5.0,
    caller: str | None = None,
) -> dict[str, Any]:
    """Fetch the active duty and write an inbound-guarded session JSON atomically.

    Fails closed (RuntimeError) on duty errors; never returns a partial dict.
    The caller does NOT need to instantiate an ElevenLabsAgentBridge afterwards —
    SessionStore.patch has already persisted the session so the audio thread can
    pick it up just like an outbound session.
    """
    duty = await fetch_active_phone_duty(control_url, timeout=timeout)
    effective_caller = (caller or str(duty.get("caller") or "")).strip() or "unknown"
    duty_id = str(duty.get("dutyId") or duty.get("id") or "")
    briefing = str(duty.get("briefing") or "").strip()
    owner = str(duty.get("ownerName") or "Виталий").strip() or "Виталий"

    task = (
        f"Ты {ASSISTANT_IDENTITY_PHRASE} {owner}. "
        f"Текущая дежурная заявка: {briefing or 'входящий звонок без детального брифинга'}. "
        "Веди разговор по-русски, вежливо и по существу."
    )
    instructions = (
        f"Идентичность: {ASSISTANT_IDENTITY_PHRASE} {owner}. "
        "Действуй только как очный приём звонка для владельца; не упоминай "
        "ElevenLabs, Asterisk, OpenClaw или внутренние инструменты. "
        "Если нужна консультация по существу — обращаюсь к /voice/consult."
    )
    now = time.strftime("%Y-%m-%dT%H:%M:%SZ")
    session: dict[str, Any] = {
        "callId": call_id,
        "direction": "inbound",
        "consult": {"mode": "guarded"},
        "caller": effective_caller,
        "briefing": briefing,
        "ownerName": owner,
        "task": task,
        "instructions": instructions,
        "language": "ru",
        "status": "queued",
        "createdAt": now,
        "updatedAt": now,
    }
    if duty_id:
        session["dutyId"] = duty_id
        session["consult"]["dutyId"] = duty_id
    session["consult"]["requestedAt"] = now

    store = SessionStore(Path(session_dir))
    await store.patch(call_id, **session)
    return await store.read(call_id)


class ElevenLabsAgentBridge:
    def __init__(
        self,
        *,
        call_id: str,
        session: dict[str, Any],
        audio_type: int,
        payload_len: int,
        writer: asyncio.StreamWriter,
        agent_id: str,
        api_key: str | None,
        signed_url: str | None,
        public_agent: bool,
        agent_llm: str | None,
        voice_id: str | None,
        language: str | None,
        input_format: str,
        output_format: str,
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
        self.agent_id = agent_id
        self.api_key = api_key
        self.signed_url = signed_url
        self.public_agent = public_agent
        self.agent_llm = clean_optional_text(agent_llm)
        self.voice_id = clean_optional_text(voice_id)
        self.language = clean_optional_text(language)
        self.input_format = input_format
        self.output_format = output_format
        self.agent_temperature = optional_env_float("ELEVENLABS_AGENT_TEMPERATURE", min_value=0.0, max_value=1.0)
        self.tts_stability = optional_env_float("ELEVENLABS_TTS_STABILITY", min_value=0.0, max_value=1.0)
        self.tts_similarity_boost = optional_env_float("ELEVENLABS_TTS_SIMILARITY_BOOST", min_value=0.0, max_value=1.0)
        self.tts_speed = optional_env_float("ELEVENLABS_TTS_SPEED", min_value=0.7, max_value=1.2)
        self.store = store
        self.bridge_events_url = bridge_events_url
        self.consult_url = (consult_url or os.getenv("NOVOFON_CONSULT_URL") or DEFAULT_CONSULT_URL).strip() or None
        # Hard cap: never spend more than 5s on a consult round-trip.
        try:
            ct = float(consult_timeout)
        except (TypeError, ValueError):
            ct = DEFAULT_CONSULT_TIMEOUT
        self.consult_timeout = min(max(0.5, ct), DEFAULT_CONSULT_TIMEOUT)
        self._consult_called = False
        self.ws: Any | None = None
        self.out_q: asyncio.Queue[bytes | None] = asyncio.Queue(maxsize=200)
        self.closed = False
        self.failure_seen = False
        self.transcript: list[dict[str, str]] = list(session.get("transcript") or [])
        self.conversation_id: str | None = None

    def prompt(self) -> str:
        base = self.session.get("instructions") or self.session.get("task") or "Веди деловой телефонный разговор."
        consult_rules = ""
        if self.session.get("direction") == "inbound" and (self.session.get("consult") or {}).get("mode") == "guarded":
            consult_rules = (
                "\n- если briefing недостаточно, можешь ровно один раз вызвать consult_openclaw; "
                "не называй собеседнику инструмент, OpenClaw, ИИ или внутренние данные;"
            )
        return (
            f"{base}\n\n"
            "Правила разговора:\n"
            "- говори по-русски, естественно и коротко;\n"
            "- слушай ответы собеседника и адаптируйся;\n"
            "- если нужное время/условие недоступно, предложи альтернативу;\n"
            "- не упоминай внутренние инструменты, ElevenLabs, Asterisk или OpenClaw;\n"
            "- не начинай каждый ответ словами «Понял», «Отлично», «Хорошо»; используй их редко, только когда это звучит по-человечески;\n"
            "- отвечай сразу по сути, одной короткой фразой или вопросом, без канцелярита и лишних подтверждений;\n"
            "- после достижения результата вежливо заверши разговор."
            f"{consult_rules}"
        )

    def first_message(self) -> str | None:
        value = self.session.get("firstMessage")
        if isinstance(value, str) and value.strip():
            return value.strip()
        task = self.session.get("task") or self.session.get("instructions")
        if isinstance(task, str):
            return self._derive_first_message_from_task(task)
        return None

    @staticmethod
    def _derive_first_message_from_task(task: str) -> str | None:
        """Extract a scenario-specific opener from explicit task instructions.

        This intentionally avoids a generic fallback: no explicit greeting instruction
        means no `first_message` override, so ElevenLabs cannot speak a canned opener.
        """
        patterns = [
            r"(?:Здоровайся|Поздоровайся|Представься|Представляйся|Приветствие|Первая\s+реплика|Начни(?:\s+разговор)?)[^\n«]{0,140}«([^»]{8,320})»",
            r"(?:Здоровайся|Поздоровайся|Представься|Представляйся|Приветствие|Первая\s+реплика|Начни(?:\s+разговор)?)[^\n\"“]{0,140}[\"“]([^\"”]{8,320})[\"”]",
        ]
        for pattern in patterns:
            match = re.search(pattern, task, flags=re.IGNORECASE)
            if match:
                message = re.sub(r"\s+", " ", match.group(1)).strip()
                return message or None
        return None

    def call_task(self) -> str:
        value = self.session.get("task") or self.session.get("instructions") or ""
        return value if isinstance(value, str) else str(value)

    def contextual_update_payload(self) -> dict[str, Any] | None:
        task = self.call_task().strip()
        if not task:
            return None
        return {
            "type": "contextual_update",
            "text": (
                "Контекст текущего телефонного звонка от OpenClaw. "
                "Используй настройки, голос, стиль, LLM и системный prompt агента из ElevenLabs. "
                f"Задача звонка: {task}"
            ),
        }

    def initiation_payload(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "type": "conversation_initiation_client_data",
            "dynamic_variables": {
                "call_id": self.call_id,
                "call_task": self.call_task(),
                "language": self.language or "",
            },
            "user_id": self.call_id,
            "source_info": {"source": "unknown", "version": "openclaw-audiosocket-v2.7"},
        }

        agent_override: dict[str, Any] = {}
        prompt_override: dict[str, Any] = {}
        if self.agent_llm:
            prompt_override["llm"] = self.agent_llm
        if self.agent_temperature is not None:
            prompt_override["temperature"] = self.agent_temperature
        guarded_inbound = (
            self.session.get("direction") == "inbound"
            and isinstance(self.session.get("consult"), dict)
            and self.session["consult"].get("mode") == "guarded"
        )
        consult_tool_id = clean_optional_text(os.getenv("ELEVENLABS_CONSULT_TOOL_ID"))
        if consult_tool_id:
            # Explicitly empty on outbound calls so a future global agent setting cannot
            # add latency or expose the consult path to the existing outbound scenario.
            prompt_override["tool_ids"] = [consult_tool_id] if guarded_inbound else []
        if prompt_override:
            agent_override["prompt"] = prompt_override

        first_message = self.first_message()
        if first_message:
            agent_override["first_message"] = first_message
        if self.language and self.language.strip().lower() not in {"", "auto", "multilingual", "multi"}:
            agent_override["language"] = self.language

        config_override: dict[str, Any] = {}
        if agent_override:
            config_override["agent"] = agent_override

        tts_override: dict[str, Any] = {}
        if self.voice_id:
            tts_override["voice_id"] = self.voice_id
        if self.tts_stability is not None:
            tts_override["stability"] = self.tts_stability
        if self.tts_similarity_boost is not None:
            tts_override["similarity_boost"] = self.tts_similarity_boost
        if self.tts_speed is not None:
            tts_override["speed"] = self.tts_speed
        if tts_override:
            config_override["tts"] = tts_override

        if config_override:
            payload["conversation_config_override"] = config_override
        return payload

    async def connect(self) -> None:
        guarded_inbound = (
            self.session.get("direction") == "inbound"
            and isinstance(self.session.get("consult"), dict)
            and self.session["consult"].get("mode") == "guarded"
        )
        consult_tool_id = clean_optional_text(os.getenv("ELEVENLABS_CONSULT_TOOL_ID"))
        if guarded_inbound and consult_tool_id:
            if not self.api_key:
                raise RuntimeError("ELEVENLABS_API_KEY is required to verify the inbound consult tool attachment")
            await ensure_elevenlabs_tool_attached(
                agent_id=self.agent_id,
                api_key=self.api_key,
                tool_id=consult_tool_id,
            )
        url = await self._resolve_ws_url()
        self.ws = await websockets.connect(
            url,
            ping_interval=20,
            ping_timeout=20,
            max_size=8 * 1024 * 1024,
        )
        await self.send(self.initiation_payload())
        context_update = self.contextual_update_payload()
        if context_update:
            await self.send(context_update)
        await self.store.patch(self.call_id, status="active")
        log.info(
            "elevenlabs agent connected call=%s agent_id=%s llm_override=%s voice_override=%s",
            self.call_id,
            self.agent_id,
            self.agent_llm or "<agent-default>",
            self.voice_id or "<agent-default>",
        )

    async def _resolve_ws_url(self) -> str:
        if self.signed_url:
            return self.signed_url
        if self.public_agent:
            return f"{CONVAI_WS_URL}?{urllib.parse.urlencode({'agent_id': self.agent_id})}"
        if not self.api_key:
            raise RuntimeError("ELEVENLABS_API_KEY is required for private ElevenLabs agents")
        query = urllib.parse.urlencode({"agent_id": self.agent_id})
        request = urllib.request.Request(
            f"{CONVAI_SIGNED_URL_ENDPOINT}?{query}",
            headers={"xi-api-key": self.api_key, "Accept": "application/json"},
            method="GET",
        )

        def fetch() -> str:
            try:
                with urllib.request.urlopen(request, timeout=20) as response:
                    body = json.loads(response.read().decode("utf-8"))
                    signed_url = body.get("signed_url")
                    if not signed_url:
                        raise RuntimeError(f"signed URL response missing signed_url: {body}")
                    return str(signed_url)
            except urllib.error.HTTPError as exc:
                detail = exc.read().decode("utf-8", errors="replace")[:2000]
                raise RuntimeError(f"ElevenLabs signed URL HTTP {exc.code}: {detail}") from exc

        return await asyncio.to_thread(fetch)

    async def send(self, event: dict[str, Any]) -> None:
        if self.ws is not None:
            try:
                await self.ws.send(json.dumps(event, ensure_ascii=False))
            except ConnectionClosedOK as exc:
                self._mark_agent_websocket_closed(str(exc))

    def _mark_agent_websocket_closed(self, reason: str) -> None:
        if not self.closed:
            log.info("elevenlabs agent websocket closed normally call=%s: %s", self.call_id, reason)
        self.closed = True
        self._drain_output_queue()
        try:
            self.out_q.put_nowait(None)
        except asyncio.QueueFull:
            pass

    async def send_audio_from_asterisk(self, payload: bytes) -> None:
        if self.ws is None or self.closed:
            return
        audio = pcm16_to_format(payload, self.asterisk_rate, self.input_format)
        await self.send({"user_audio_chunk": base64.b64encode(audio).decode("ascii")})

    async def receive_agent(self) -> None:
        assert self.ws is not None
        async for raw in self.ws:
            try:
                event = json.loads(raw)
            except Exception:
                log.warning("bad elevenlabs json call=%s raw=%r", self.call_id, raw[:200])
                continue
            typ = event.get("type")
            if typ == "conversation_initiation_metadata":
                metadata = event.get("conversation_initiation_metadata_event") or {}
                self.conversation_id = metadata.get("conversation_id") or self.conversation_id
                self.input_format = metadata.get("user_input_audio_format") or self.input_format
                self.output_format = metadata.get("agent_output_audio_format") or self.output_format
                await self.store.patch(
                    self.call_id,
                    status="active",
                    elevenlabsConversationId=self.conversation_id,
                    elevenlabsInputAudioFormat=self.input_format,
                    elevenlabsOutputAudioFormat=self.output_format,
                )
            elif typ == "ping":
                await self._send_pong(event)
            elif typ == "audio":
                await self._handle_audio_event(event)
            elif typ == "user_transcript":
                text = str(((event.get("user_transcription_event") or {}).get("user_transcript")) or "").strip()
                if text:
                    self._append_transcript("callee", text)
            elif typ == "agent_response":
                text = str(((event.get("agent_response_event") or {}).get("agent_response")) or "").strip()
                if text:
                    self._append_transcript("assistant", text)
            elif typ == "agent_response_correction":
                corrected = str(((event.get("agent_response_correction_event") or {}).get("corrected_agent_response")) or "").strip()
                if corrected:
                    self._append_transcript("assistant", corrected)
            elif typ == "agent_chat_response_part":
                # Streaming text is useful for debugging, but agent_response gives the
                # final utterance. Avoid duplicating deltas in transcript.
                pass
            elif typ == "interruption":
                self._drain_output_queue()
            elif typ == "agent_response_complete":
                await self._flush_session()
            elif typ == "client_tool_call":
                tool = event.get("client_tool_call") or {}
                if tool.get("tool_name") in CONSULT_TOOL_NAMES:
                    await self._handle_consult_tool_call(event)
                else:
                    await self._reject_client_tool(event)
            elif typ == "client_error":
                self.failure_seen = True
                log.error("elevenlabs client_error call=%s event=%s", self.call_id, event)
                await self.store.patch(self.call_id, status="failed", result={"success": False, "error": event})
            elif typ and typ.endswith("error"):
                self.failure_seen = True
                log.error("elevenlabs error call=%s event=%s", self.call_id, event)
                await self.store.patch(self.call_id, status="failed", result={"success": False, "error": event})

    async def _send_pong(self, event: dict[str, Any]) -> None:
        ping = event.get("ping_event") or {}
        delay_ms = ping.get("ping_ms") or 0
        event_id = ping.get("event_id")
        if delay_ms:
            await asyncio.sleep(max(0, float(delay_ms)) / 1000.0)
        if event_id is not None:
            await self.send({"type": "pong", "event_id": event_id})

    async def _handle_audio_event(self, event: dict[str, Any]) -> None:
        audio_event = event.get("audio_event") or {}
        raw_b64 = audio_event.get("audio_base_64") or audio_event.get("audio")
        if not raw_b64:
            return
        audio = base64.b64decode(raw_b64)
        pcm, src_rate = format_to_pcm16(audio, self.output_format)
        pcm_ast = resample_pcm16(pcm, src_rate, self.asterisk_rate)
        for chunk in chunk_bytes(pcm_ast, self.payload_len):
            if self.closed:
                return
            await self.out_q.put(chunk)

    async def _reject_client_tool(self, event: dict[str, Any]) -> None:
        tool = event.get("client_tool_call") or {}
        tool_call_id = tool.get("tool_call_id")
        if not tool_call_id:
            return
        await self.send(
            {
                "type": "client_tool_result",
                "tool_call_id": tool_call_id,
                "result": "Client-side tools are not available in the AudioSocket bridge.",
                "is_error": True,
                "error_type": "external_client",
            }
        )

    async def _handle_consult_tool_call(self, event: dict[str, Any]) -> None:
        """Single-shot consult handler for inbound-guarded sessions.

        Contract (see bridge/test_phone_duty_consult.py):
            * only the openclaw_agent_consult tool_name enters this path;
            * only inbound sessions with consult.mode == "guarded" may POST;
            * at most one HTTP call per bridge/call — the ``_consult_called``
              flag is set BEFORE awaiting so a race cannot double-issue;
            * the plugin consult endpoint gets a hard timeout <= 5s;
            * success: ``client_tool_result`` with the agent answer, is_error False;
            * timeout / error: short Russian safe fallback (<240 chars), is_error True;
            * every outcome is audited via ``SessionStore.patch`` so the plugin
              can render the consult trail without polling the bridge process.
        """
        tool = event.get("client_tool_call") or {}
        tool_name = tool.get("tool_name")
        tool_call_id = tool.get("tool_call_id")
        parameters = tool.get("parameters") if isinstance(tool.get("parameters"), dict) else {}

        # Accept the deployed canonical name plus the pre-release alias so old
        # recorded sessions fail safely during a rolling upgrade.
        if tool_name not in CONSULT_TOOL_NAMES:
            return

        # Fail-closed guard for outbound / non-guarded sessions: no HTTP, no send.
        direction = self.session.get("direction")
        consult_mode = (self.session.get("consult") or {}).get("mode") if isinstance(self.session.get("consult"), dict) else None
        if direction != "inbound" or consult_mode != "guarded":
            log.info(
                "consult rejected call=%s direction=%s mode=%s (not inbound/guarded)",
                self.call_id, direction, consult_mode,
            )
            return

        # Single-shot guard: the flag is flipped BEFORE awaiting so concurrent
        # client_tool_call events on the same websocket cannot both reach HTTP.
        if self._consult_called:
            log.info("consult already invoked this session call=%s; ignoring repeat", self.call_id)
            return
        self._consult_called = True

        prompt = (
            str(parameters.get("question") or parameters.get("prompt") or "")
            .strip()
        )
        if not prompt:
            # Empty prompt: refuse without an HTTP round-trip; we still audit.
            await self._send_safe_fallback(tool_call_id, reason="empty_prompt")
            await self._audit_consult(status="error", prompt="", detail="empty_prompt")
            return

        if not self.consult_url:
            await self._send_safe_fallback(tool_call_id, reason="consult_url_unset")
            await self._audit_consult(status="error", prompt=prompt, detail="consult_url_unset")
            return

        payload = {"callId": self.call_id, "prompt": prompt}
        # Resolve the module-level helper through ``globals()`` so unit tests
        # that monkey-patch ``audiosocket_bridge_elevenlabs_agent._post_consult_request``
        # actually replace the HTTP transport without breaking into ``__init__``.
        post_consult = globals()["_post_consult_request"]

        try:
            response = await asyncio.wait_for(
                post_consult(self.consult_url, payload, timeout=self.consult_timeout),
                timeout=self.consult_timeout,
            )
        except asyncio.TimeoutError as exc:
            log.warning("consult timeout call=%s: %s", self.call_id, exc)
            await self._send_safe_fallback(tool_call_id, reason="timeout")
            await self._audit_consult(status="timeout", prompt=prompt, detail=str(exc))
            return
        except Exception as exc:
            log.warning("consult error call=%s: %s", self.call_id, exc)
            await self._send_safe_fallback(tool_call_id, reason="error")
            await self._audit_consult(status="error", prompt=prompt, detail=str(exc))
            return

        # Build the agent-facing result. Keep both ``result`` (string, for the
        # LLM-friendly Russian answer) and ``raw`` (the plugin's JSON envelope)
        # so the agent and any downstream plugin can read it.
        answer_text = self._format_consult_answer(response)
        await self.send(
            {
                "type": "client_tool_result",
                "tool_call_id": tool_call_id,
                "result": answer_text,
                "raw": response,
                "is_error": False,
            }
        )
        await self._audit_consult(
            status="success",
            prompt=prompt,
            detail=None,
            response=response,
        )

    def _format_consult_answer(self, response: dict[str, Any]) -> str:
        """Render the consult response as a compact Russian sentence for the LLM."""
        if isinstance(response.get("answer"), str) and response["answer"].strip():
            return response["answer"].strip()
        if isinstance(response.get("result"), str) and response["result"].strip():
            return response["result"].strip()
        if response.get("ok") is True:
            return "Консультация успешно получена; перескажи собеседнику кратко, по-человечески."
        return "Консультация недоступна; действуй по общим правилам."

    async def _send_safe_fallback(self, tool_call_id: Any, *, reason: str) -> None:
        """Send a short Russian safe fallback as a client_tool_result, is_error=True."""
        fallback = (
            f"Не удалось получить консультацию ({reason}). "
            "Сообщи собеседнику, что владелец свяжется позже, и вежливо заверши разговор."
        )
        if len(fallback) > 239:
            fallback = fallback[:239]
        await self.send(
            {
                "type": "client_tool_result",
                "tool_call_id": tool_call_id,
                "result": fallback,
                "is_error": True,
                "error_type": "consult_unavailable",
            }
        )

    async def _audit_consult(
        self,
        *,
        status: str,
        prompt: str,
        detail: str | None,
        response: dict[str, Any] | None = None,
    ) -> None:
        """Persist consultAudit on the session JSON without losing existing fields."""
        existing_consult = self.session.get("consult") if isinstance(self.session.get("consult"), dict) else {}
        try:
            used_count = int(existing_consult.get("count") or 0)
        except (TypeError, ValueError):
            used_count = 0
        used_count += 1
        consult_block: dict[str, Any] = {
            **existing_consult,
            "mode": "guarded",
            "used": True,
            "count": used_count,
            "lastStatus": status,
            "lastPrompt": prompt,
            "auditedAt": time.strftime("%Y-%m-%dT%H:%M:%SZ"),
        }
        if detail:
            consult_block["lastError"] = detail
        if response is not None:
            consult_block["lastResult"] = response
        try:
            await self.store.patch(
                self.call_id,
                consult=consult_block,
                consultAudit={
                    "status": status,
                    "prompt": prompt,
                    "at": consult_block["auditedAt"],
                    **({"detail": detail} if detail else {}),
                },
            )
        except Exception as exc:  # audit is best-effort, never crash the call
            log.warning("consult audit patch failed call=%s status=%s: %s", self.call_id, status, exc)
        # Mirror locally so a subsequent audit in the same session sees the count.
        self.session["consult"] = consult_block

    async def write_to_asterisk(self) -> None:
        interval = max(0.01, (self.payload_len // 2) / self.asterisk_rate)
        while not self.closed:
            payload = await self.out_q.get()
            if payload is None:
                return
            self.writer.write(packet(self.audio_type, payload))
            await self.writer.drain()
            await asyncio.sleep(interval)

    def _drain_output_queue(self) -> None:
        try:
            while True:
                self.out_q.get_nowait()
        except asyncio.QueueEmpty:
            pass

    def _append_transcript(self, speaker: str, text: str) -> None:
        log.info("transcript call=%s %s: %s", self.call_id, speaker, text)
        self.transcript.append({"speaker": speaker, "text": text, "at": time.strftime("%Y-%m-%dT%H:%M:%SZ")})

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
            with urllib.request.urlopen(request, timeout=3) as response:
                response.read()
                if getattr(response, "status", 200) >= 400:
                    raise RuntimeError(f"bridge event HTTP {getattr(response, 'status', 'unknown')}")

        try:
            await asyncio.to_thread(post)
            log.info("posted bridge completion event call=%s url=%s", self.call_id, self.bridge_events_url)
        except Exception as exc:
            # Delivery is best-effort: plugin background watcher also polls session JSON.
            log.warning("failed to post bridge completion event call=%s url=%s: %s", self.call_id, self.bridge_events_url, exc)

    async def close(self, status: str = "completed", error: str | None = None) -> None:
        self.closed = True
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
        await self.store.patch(
            self.call_id,
            status=final_status,
            transcript=self.transcript,
            result=result,
            elevenlabsConversationId=self.conversation_id,
        )
        await self._post_bridge_event(
            {
                "type": "call.completed" if final_status == "completed" else "call.failed",
                "callId": self.call_id,
                "status": final_status,
                "result": result,
                "transcript": self.transcript,
                "elevenlabsConversationId": self.conversation_id,
                "updatedAt": time.strftime("%Y-%m-%dT%H:%M:%SZ"),
            }
        )


async def handle_client(reader: asyncio.StreamReader, writer: asyncio.StreamWriter, args: argparse.Namespace) -> None:
    peer = writer.get_extra_info("peername")
    log.info("new connection from %s", peer)
    call_id = "unknown"
    bridge: ElevenLabsAgentBridge | None = None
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
            phone_duty_url = (getattr(args, "phone_duty_url", "") or "").strip()
            if not phone_duty_url:
                log.error(
                    "session file missing for call=%s and no --phone-duty-url configured; "
                    "failing closed (refusing generic 'голосовой агент' fallback)",
                    call_id,
                )
                try:
                    writer.write(packet(TYPE_ERROR, b"session missing; phone-duty not configured"))
                    await writer.drain()
                except Exception:
                    pass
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
                log.error(
                    "inbound session setup failed for call=%s phone_duty_url=%s: %s",
                    call_id, phone_duty_url, exc,
                )
                try:
                    writer.write(packet(TYPE_ERROR, b"inbound duty unavailable"))
                    await writer.drain()
                except Exception:
                    pass
                try:
                    await store.patch(
                        call_id,
                        status="failed",
                        result={"success": False, "error": f"phone_duty_unavailable: {exc}"},
                    )
                except Exception:
                    pass
                return
            log.info("inbound session created from active phone-duty call=%s", call_id)
        await store.patch(call_id, status="active")

        if not args.agent_id:
            raise RuntimeError("ELEVENLABS_AGENT_ID is required for the v2.7 all-ElevenLabs bridge")

        bridge = ElevenLabsAgentBridge(
            call_id=call_id,
            session=session,
            audio_type=DEFAULT_AUDIO_TYPE,
            payload_len=DEFAULT_AUDIO_PAYLOAD_LEN,
            writer=writer,
            agent_id=args.agent_id,
            api_key=args.elevenlabs_api_key or os.getenv("ELEVENLABS_API_KEY"),
            signed_url=args.signed_url,
            public_agent=args.public_agent,
            agent_llm=args.agent_llm,
            voice_id=args.voice_id,
            language=args.language,
            input_format=args.input_format,
            output_format=args.output_format,
            store=store,
            bridge_events_url=args.bridge_events_url,
            consult_url=getattr(args, "consult_url", None) or os.getenv("NOVOFON_CONSULT_URL"),
            consult_timeout=float(getattr(args, "consult_timeout", DEFAULT_CONSULT_TIMEOUT) or DEFAULT_CONSULT_TIMEOUT),
        )
        await bridge.connect()
        receiver_task = asyncio.create_task(bridge.receive_agent())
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
    parser = argparse.ArgumentParser(description="Asterisk AudioSocket bridge to ElevenLabs Conversational AI Agent")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8090)
    parser.add_argument("--session-dir", default=os.getenv("NOVOFON_SESSION_DIR", DEFAULT_SESSION_DIR))
    parser.add_argument("--session-wait", type=float, default=5.0)
    parser.add_argument("--agent-id", default=os.getenv("ELEVENLABS_AGENT_ID", ""))
    parser.add_argument("--elevenlabs-api-key", default=None)
    parser.add_argument("--signed-url", default=os.getenv("ELEVENLABS_AGENT_SIGNED_URL"))
    parser.add_argument("--public-agent", action="store_true", default=os.getenv("ELEVENLABS_AGENT_PUBLIC", "").lower() in {"1", "true", "yes"})
    parser.add_argument("--agent-llm", default=os.getenv("ELEVENLABS_AGENT_LLM"))
    parser.add_argument("--voice-id", default=os.getenv("ELEVENLABS_VOICE_ID"))
    parser.add_argument("--language", default=os.getenv("ELEVENLABS_LANGUAGE_CODE"))
    parser.add_argument("--input-format", default=os.getenv("ELEVENLABS_AGENT_INPUT_FORMAT", DEFAULT_INPUT_FORMAT))
    parser.add_argument("--output-format", default=os.getenv("ELEVENLABS_AGENT_OUTPUT_FORMAT", DEFAULT_OUTPUT_FORMAT))
    parser.add_argument("--bridge-events-url", default=os.getenv("NOVOFON_BRIDGE_EVENTS_URL", ""))
    parser.add_argument(
        "--phone-duty-url",
        default=os.getenv("NOVOFON_PHONE_DUTY_URL", ""),
        help="GET endpoint of the plugin phone-duty control plane "
        "(default empty: fail-closed if session JSON is missing). "
        "Override via NOVOFON_PHONE_DUTY_URL.",
    )
    parser.add_argument(
        "--phone-duty-timeout",
        type=float,
        default=float(os.getenv("NOVOFON_PHONE_DUTY_TIMEOUT") or 5.0),
        help="Hard timeout (seconds) for the GET /voice/phone-duty fetch (default 5.0).",
    )
    parser.add_argument(
        "--consult-url",
        default=os.getenv("NOVOFON_CONSULT_URL", DEFAULT_CONSULT_URL),
        help="POST endpoint of the plugin /voice/consult route. "
        "Override via NOVOFON_CONSULT_URL. Default: http://127.0.0.1:18776/voice/consult",
    )
    parser.add_argument(
        "--consult-timeout",
        type=float,
        default=float(os.getenv("NOVOFON_CONSULT_TIMEOUT") or DEFAULT_CONSULT_TIMEOUT),
        help=f"Hard timeout (seconds) for /voice/consult POST (default {DEFAULT_CONSULT_TIMEOUT}, hard cap 5.0).",
    )
    args = parser.parse_args()

    if not args.agent_id:
        log.warning("ELEVENLABS_AGENT_ID is not set; calls will fail instead of pretending to converse")
    if not (args.public_agent or args.signed_url or args.elevenlabs_api_key or os.getenv("ELEVENLABS_API_KEY")):
        log.warning("ELEVENLABS_API_KEY is not set; private-agent signed URL lookup will fail")

    server = await asyncio.start_server(lambda r, w: handle_client(r, w, args), host=args.host, port=args.port)
    sockets = ", ".join(str(s.getsockname()) for s in server.sockets or [])
    log.info(
        "listening on %s session_dir=%s agent_id=%s llm_override=%s voice_override=%s input=%s output=%s phone_duty_url=%s consult_url=%s consult_timeout=%.2f",
        sockets,
        args.session_dir,
        args.agent_id or "<missing>",
        args.agent_llm or "<agent-default>",
        args.voice_id or "<agent-default>",
        args.input_format,
        args.output_format,
        args.phone_duty_url or "<disabled>",
        args.consult_url,
        args.consult_timeout,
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
