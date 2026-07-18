#!/usr/bin/env python3
"""Production-oriented GenVoice Realtime TTS WebSocket transport.

The client owns exactly one WebSocket reader task. Callers stream text deltas
with ``send_text_delta`` while independently consuming decoded PCM chunks from
``audio_chunks``. Interrupt drains server-side in-flight chunks but never
exposes them to playback.
"""

from __future__ import annotations

import asyncio
import base64
import json
import logging
from typing import Any, AsyncIterator

import websockets
from websockets.exceptions import ConnectionClosed

log = logging.getLogger("genvoice-realtime-tts")

DEFAULT_WS_URL = "wss://api.genvoice.ru/v1/api/tts/stream"
OUTPUT_RATES = {
    "pcm_8000": 8000,
    "pcm_16000": 16000,
    "pcm_24000": 24000,
}


class GenVoiceRealtimeTtsClient:
    def __init__(
        self,
        *,
        api_key: str,
        voice_id: str,
        ws_url: str = DEFAULT_WS_URL,
        output_format: str = "pcm_8000",
        speed: float = 1.0,
        inactivity_timeout: int = 180,
        first_chunk_threshold: int = 50,
        subsequent_chunk_threshold: int = 80,
        connect_timeout: float = 15.0,
        interrupt_timeout: float = 5.0,
        ping_interval: float = 15.0,
    ) -> None:
        if not api_key.strip():
            raise ValueError("GENVOICE_API_KEY is required")
        if not voice_id.strip():
            raise ValueError("GENVOICE_VOICE_ID is required")
        if output_format not in OUTPUT_RATES:
            raise ValueError(f"unsupported GenVoice PCM output format: {output_format}")
        if not 0.5 <= float(speed) <= 1.5:
            raise ValueError("GenVoice speed must be between 0.5 and 1.5")
        if not 5 <= int(inactivity_timeout) <= 180:
            raise ValueError("GenVoice inactivity_timeout must be between 5 and 180 seconds")
        if not 50 <= int(first_chunk_threshold) <= 200:
            raise ValueError("GenVoice first_chunk_threshold must be between 50 and 200")
        if int(subsequent_chunk_threshold) < 1:
            raise ValueError("GenVoice subsequent_chunk_threshold must be positive")

        self.api_key = api_key.strip()
        self.voice_id = voice_id.strip()
        self.ws_url = ws_url.strip() or DEFAULT_WS_URL
        self.output_format = output_format
        self.output_rate = OUTPUT_RATES[output_format]
        self.model_id = "genvoice-realtime"
        self.speed = float(speed)
        self.inactivity_timeout = int(inactivity_timeout)
        self.first_chunk_threshold = int(first_chunk_threshold)
        self.subsequent_chunk_threshold = int(subsequent_chunk_threshold)
        self.connect_timeout = max(1.0, float(connect_timeout))
        self.interrupt_timeout = min(max(0.5, float(interrupt_timeout)), 5.0)
        self.ping_interval = max(0.0, float(ping_interval))

        self.ws: Any | None = None
        self.session_id: str | None = None
        self._send_lock = asyncio.Lock()
        self._ready = asyncio.Event()
        self._generation_finished = asyncio.Event()
        self._receive_task: asyncio.Task[Any] | None = None
        self._ping_task: asyncio.Task[Any] | None = None
        self._audio_queue: asyncio.Queue[tuple[str, bytes | BaseException | None]] = asyncio.Queue(maxsize=64)
        self._generation_active = False
        self._suppress_audio = False
        self._closing = False
        self._fatal_error: BaseException | None = None

    @property
    def generation_active(self) -> bool:
        return self._generation_active

    async def connect(self) -> None:
        if self.ws is not None:
            return
        self._closing = False
        self.ws = await websockets.connect(
            self.ws_url,
            ping_interval=None,
            max_size=8 * 1024 * 1024,
            close_timeout=3,
        )
        self._receive_task = asyncio.create_task(self._receive_loop(), name="genvoice-receive")
        await self._send(
            {
                "event": "session.begin",
                "api_key": self.api_key,
                "voice_id": self.voice_id,
                "speed": self.speed,
                "output_format": self.output_format,
                "inactivity_timeout": self.inactivity_timeout,
                "buffer_config": {
                    "first_chunk_threshold": self.first_chunk_threshold,
                    "subsequent_chunk_threshold": self.subsequent_chunk_threshold,
                },
            }
        )
        try:
            await asyncio.wait_for(self._ready.wait(), timeout=self.connect_timeout)
        except asyncio.TimeoutError as exc:
            await self.close()
            raise RuntimeError("GenVoice session.created timeout") from exc
        if self._fatal_error is not None:
            error = self._fatal_error
            await self.close()
            raise RuntimeError(f"GenVoice session failed: {error}") from error
        if self.ping_interval > 0:
            self._ping_task = asyncio.create_task(self._ping_loop(), name="genvoice-ping")
        log.info(
            "GenVoice session ready session_id=%s voice_id=%s output=%s",
            self.session_id or "<unknown>",
            self.voice_id,
            self.output_format,
        )

    async def start_utterance(self) -> None:
        await self.connect()
        if self._fatal_error is not None:
            raise RuntimeError(f"GenVoice transport failed: {self._fatal_error}")
        if self._generation_active:
            raise RuntimeError("GenVoice generation is already active")
        self._drain_audio_queue()
        self._generation_finished.clear()
        self._suppress_audio = False
        self._generation_active = True

    async def send_text_delta(self, text: str, *, flush: bool = False) -> None:
        if not text:
            return
        if not self._generation_active:
            raise RuntimeError("start_utterance() must be called before text.chunk")
        await self._send({"event": "text.chunk", "text": text, "flush": bool(flush)})

    async def finish_utterance(self) -> None:
        if not self._generation_active:
            return
        await self._send({"event": "text.end"})

    async def audio_chunks(self) -> AsyncIterator[bytes]:
        while True:
            kind, value = await self._audio_queue.get()
            if kind == "audio":
                assert isinstance(value, bytes)
                yield value
            elif kind == "error":
                assert isinstance(value, BaseException)
                raise value
            else:
                return

    async def interrupt(self) -> None:
        if not self._generation_active:
            self._drain_audio_queue()
            return
        self._suppress_audio = True
        self._drain_audio_queue()
        await self._send({"event": "interrupt"})
        try:
            await asyncio.wait_for(self._generation_finished.wait(), timeout=self.interrupt_timeout)
        except asyncio.TimeoutError as exc:
            self._generation_active = False
            self._drain_audio_queue()
            self._audio_queue.put_nowait(("done", None))
            raise RuntimeError("GenVoice interrupt confirmation timeout") from exc
        finally:
            self._suppress_audio = False

    async def synthesize(self, text: str) -> bytes:
        await self.start_utterance()
        await self.send_text_delta(text, flush=True)
        await self.finish_utterance()
        parts = [chunk async for chunk in self.audio_chunks()]
        return b"".join(parts)

    async def close(self) -> None:
        if self._closing:
            return
        self._closing = True
        try:
            if self._generation_active:
                try:
                    await self.interrupt()
                except Exception as exc:
                    log.warning("GenVoice interrupt during close failed: %s", exc)
            if self.ws is not None:
                try:
                    await self._send({"event": "session.end"})
                except Exception:
                    pass
                try:
                    await asyncio.wait_for(self.ws.close(), timeout=3.0)
                except Exception:
                    pass
        finally:
            for task in (self._ping_task, self._receive_task):
                if task is not None and task is not asyncio.current_task() and not task.done():
                    task.cancel()
            self.ws = None
            self._generation_active = False
            self._drain_audio_queue()
            self._audio_queue.put_nowait(("done", None))

    async def _send(self, event: dict[str, Any]) -> None:
        if self.ws is None:
            raise RuntimeError("GenVoice WebSocket is not connected")
        async with self._send_lock:
            await self.ws.send(json.dumps(event, ensure_ascii=False))

    async def _receive_loop(self) -> None:
        assert self.ws is not None
        try:
            async for raw in self.ws:
                try:
                    event = json.loads(raw)
                except (TypeError, ValueError):
                    log.warning("ignored malformed GenVoice event")
                    continue
                typ = event.get("event")
                if typ in {"session.created", "session.ready"}:
                    self.session_id = str(event.get("session_id") or event.get("sessionId") or "") or None
                    self._ready.set()
                elif typ == "audio.chunk":
                    if self._suppress_audio or not self._generation_active:
                        continue
                    raw_audio = event.get("audio") or event.get("audio_base64") or event.get("data")
                    if raw_audio:
                        try:
                            audio = base64.b64decode(str(raw_audio), validate=True)
                        except Exception as exc:
                            await self._fail(RuntimeError(f"GenVoice invalid audio base64: {exc}"))
                            continue
                        if audio:
                            await self._audio_queue.put(("audio", audio))
                elif typ == "generation.complete":
                    self._generation_active = False
                    self._generation_finished.set()
                    await self._audio_queue.put(("done", None))
                elif typ == "generation.interrupted":
                    self._generation_active = False
                    self._drain_audio_queue()
                    self._generation_finished.set()
                    await self._audio_queue.put(("done", None))
                elif typ == "error":
                    code = str(event.get("code") or "unknown_error")
                    message = str(event.get("message") or event.get("detail") or "")
                    await self._fail(RuntimeError(f"GenVoice {code}: {message}"))
                elif typ in {"pong", "session.ended"}:
                    continue
                else:
                    log.debug("ignored GenVoice event=%s", typ)
        except asyncio.CancelledError:
            raise
        except ConnectionClosed as exc:
            if not self._closing:
                await self._fail(RuntimeError(f"GenVoice WebSocket closed: {exc}"))
        except Exception as exc:
            if not self._closing:
                await self._fail(RuntimeError(f"GenVoice receiver failed: {exc}"))
        finally:
            self._ready.set()

    async def _fail(self, error: BaseException) -> None:
        if self._fatal_error is None:
            self._fatal_error = error
        self._generation_active = False
        self._generation_finished.set()
        self._ready.set()
        self._drain_audio_queue()
        await self._audio_queue.put(("error", error))

    async def _ping_loop(self) -> None:
        try:
            while not self._closing:
                await asyncio.sleep(self.ping_interval)
                if not self._closing:
                    await self._send({"event": "ping"})
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            if not self._closing:
                await self._fail(RuntimeError(f"GenVoice keepalive failed: {exc}"))

    def _drain_audio_queue(self) -> None:
        try:
            while True:
                self._audio_queue.get_nowait()
        except asyncio.QueueEmpty:
            pass
