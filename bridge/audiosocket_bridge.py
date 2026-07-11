#!/usr/bin/env python3
"""Asterisk app_audiosocket -> OpenAI Realtime voice bridge.

The OpenClaw Novofon plugin writes a JSON session file keyed by the
AudioSocket UUID.  This bridge loads that mission, streams the callee audio to
OpenAI Realtime (STT+LLM), streams generated PCM back to Asterisk, and writes a
transcript/result back to the same session file.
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
import time
import uuid
from pathlib import Path
from typing import Any

import numpy as np
import websockets
from scipy.signal import resample_poly

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
log = logging.getLogger("audiosocket-bridge")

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
DEFAULT_MODEL = "gpt-realtime"
DEFAULT_VOICE = "alloy"
OPENAI_RATE = 24000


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
        """Read the latest session JSON. Must exist — caller guarantees creation."""
        path = self.path(call_id)
        return json.loads(path.read_text(encoding="utf-8"))


class RealtimeBridge:
    def __init__(
        self,
        *,
        call_id: str,
        session: dict[str, Any],
        audio_type: int,
        payload_len: int,
        writer: asyncio.StreamWriter,
        api_key: str,
        model: str,
        voice: str,
        store: SessionStore,
    ) -> None:
        self.call_id = call_id
        self.session = session
        self.audio_type = audio_type
        self.asterisk_rate = AUDIO_TYPE_RATES.get(audio_type, 8000)
        self.payload_len = payload_len
        self.writer = writer
        self.api_key = api_key
        self.model = model
        self.voice = voice
        self.store = store
        self.ws: Any | None = None
        self.out_q: asyncio.Queue[bytes | None] = asyncio.Queue(maxsize=200)
        self.closed = False
        self.transcript: list[dict[str, str]] = list(session.get("transcript") or [])
        self.assistant_transcript_parts: list[str] = []

    def instructions(self) -> str:
        base = self.session.get("instructions") or self.session.get("task") or "Веди деловой телефонный разговор."
        return (
            f"{base}\n\n"
            "Правила разговора:\n"
            "- говори по-русски, естественно и коротко;\n"
            "- слушай ответы собеседника и адаптируйся;\n"
            "- если нужное время/условие недоступно, предложи альтернативу;\n"
            "- не упоминай внутренние инструменты, OpenAI, Asterisk или OpenClaw;\n"
            "- после достижения результата вежливо заверши разговор."
        )

    async def connect(self) -> None:
        url = f"wss://api.openai.com/v1/realtime?model={self.model}"
        self.ws = await websockets.connect(
            url,
            additional_headers={
                "Authorization": f"Bearer {self.api_key}",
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
                    "model": self.model,
                    "output_modalities": ["audio"],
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
                        },
                        "output": {
                            "format": {"type": "audio/pcm", "rate": OPENAI_RATE},
                            "voice": self.voice,
                        },
                    },
                },
            }
        )
        await self.send(
            {
                "type": "response.create",
                "response": {
                    "output_modalities": ["audio"],
                    "instructions": f"{self.instructions()}\n\nНачни звонок: поздоровайся и сразу перейди к задаче.",
                },
            }
        )
        await self.store.patch(self.call_id, status="active")
        log.info("realtime connected call=%s model=%s voice=%s", self.call_id, self.model, self.voice)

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

    async def receive_openai(self) -> None:
        assert self.ws is not None
        async for raw in self.ws:
            try:
                event = json.loads(raw)
            except Exception:
                log.warning("bad realtime json call=%s raw=%r", self.call_id, raw[:200])
                continue
            typ = event.get("type")
            if typ in ("response.output_audio.delta", "response.audio.delta") and event.get("delta"):
                pcm24 = base64.b64decode(event["delta"])
                pcm_ast = resample_pcm16(pcm24, OPENAI_RATE, self.asterisk_rate)
                for chunk in chunk_bytes(pcm_ast, self.payload_len):
                    await self.out_q.put(chunk)
            elif typ == "input_audio_buffer.speech_started":
                # Barge-in: stop any queued bot audio and cancel current response.
                self._drain_output_queue()
                await self.send({"type": "response.cancel"})
            elif typ == "conversation.item.input_audio_transcription.completed":
                text = str(event.get("transcript") or "").strip()
                if text:
                    self._append_transcript("callee", text)
            elif typ == "response.output_audio_transcript.delta":
                text = str(event.get("delta") or "")
                if text:
                    self.assistant_transcript_parts.append(text)
            elif typ in ("response.output_audio_transcript.done", "response.audio_transcript.done", "response.output_text.done"):
                buffered_text = self._consume_assistant_transcript_buffer() if typ == "response.output_audio_transcript.done" else ""
                text = str(event.get("transcript") or event.get("text") or buffered_text).strip()
                if text:
                    self._append_transcript("assistant", text)
            elif typ == "response.done":
                text = self._consume_assistant_transcript_buffer()
                if text:
                    self._append_transcript("assistant", text)
                await self._flush_session()
            elif typ == "error":
                log.error("realtime error call=%s event=%s", self.call_id, event)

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

    def _consume_assistant_transcript_buffer(self) -> str:
        text = "".join(self.assistant_transcript_parts).strip()
        self.assistant_transcript_parts.clear()
        return text

    async def _flush_session(self) -> None:
        await self.store.patch(self.call_id, transcript=self.transcript)

    async def close(self, status: str = "completed", error: str | None = None) -> None:
        self.closed = True
        text = self._consume_assistant_transcript_buffer()
        if text:
            self._append_transcript("assistant", text)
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
        result = {"summary": "Звонок завершён; см. transcript.", "success": status == "completed"}
        if error:
            result["error"] = error
        await self.store.patch(self.call_id, status=status, transcript=self.transcript, result=result)


async def handle_client(reader: asyncio.StreamReader, writer: asyncio.StreamWriter, args: argparse.Namespace) -> None:
    peer = writer.get_extra_info("peername")
    log.info("new connection from %s", peer)
    call_id = "unknown"
    bridge: RealtimeBridge | None = None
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
        # Plugin should have written a session JSON before AudioSocket arrives.
        # If it didn't (bot frozen on reply-conflict, network blip, etc.), fall
        # back to a generic Russian greeting so the human on the line at least
        # hears the bot identify itself rather than pure silence.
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

        api_key = args.openai_api_key or os.getenv("OPENAI_API_KEY")
        if not api_key:
            raise RuntimeError("OPENAI_API_KEY is required for live conversation bridge")

        bridge = RealtimeBridge(
            call_id=call_id,
            session=session,
            audio_type=DEFAULT_AUDIO_TYPE,
            payload_len=DEFAULT_AUDIO_PAYLOAD_LEN,
            writer=writer,
            api_key=api_key,
            model=args.model,
            voice=args.voice,
            store=store,
        )
        await bridge.connect()
        receiver_task = asyncio.create_task(bridge.receive_openai())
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
    parser = argparse.ArgumentParser(description="Asterisk AudioSocket bridge to OpenAI Realtime")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8090)
    parser.add_argument("--session-dir", default=os.getenv("NOVOFON_SESSION_DIR", DEFAULT_SESSION_DIR))
    parser.add_argument("--session-wait", type=float, default=5.0)
    parser.add_argument("--model", default=os.getenv("OPENAI_REALTIME_MODEL", DEFAULT_MODEL))
    parser.add_argument("--voice", default=os.getenv("OPENAI_REALTIME_VOICE", DEFAULT_VOICE))
    parser.add_argument("--openai-api-key", default=None)
    args = parser.parse_args()

    if not (args.openai_api_key or os.getenv("OPENAI_API_KEY")):
        log.warning("OPENAI_API_KEY is not set; calls will fail instead of pretending to converse")

    server = await asyncio.start_server(lambda r, w: handle_client(r, w, args), host=args.host, port=args.port)
    sockets = ", ".join(str(s.getsockname()) for s in server.sockets or [])
    log.info("listening on %s session_dir=%s model=%s voice=%s", sockets, args.session_dir, args.model, args.voice)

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
