import asyncio
import base64
import importlib.util
import json
import pathlib
import tempfile
import types
import unittest
import uuid

BRIDGE_PATH = pathlib.Path(__file__).with_name("audiosocket_bridge_elevenlabs.py")
spec = importlib.util.spec_from_file_location("audiosocket_bridge_elevenlabs", BRIDGE_PATH)
assert spec is not None
bridge_mod = importlib.util.module_from_spec(spec)
assert spec.loader is not None
spec.loader.exec_module(bridge_mod)


class DummyStore:
    def __init__(self):
        self.patches = []

    async def patch(self, call_id, **changes):
        self.patches.append({"call_id": call_id, **changes})


class FakeWebSocket:
    def __init__(self, events=None):
        self.sent = []
        self.events = list(events or [])
        self.closed = False

    async def send(self, raw):
        self.sent.append(json.loads(raw))

    def __aiter__(self):
        self._iter = iter(self.events)
        return self

    async def __anext__(self):
        try:
            event = next(self._iter)
        except StopIteration:
            raise StopAsyncIteration
        return json.dumps(event)

    async def close(self):
        self.closed = True


class FakeTtsClient:
    def __init__(self, chunks=None):
        self.model_id = "eleven_flash_v2_5"
        self.voice_id = "voice-test"
        self.output_rate = 16000
        self.requests = []
        self.chunks = chunks if chunks is not None else [b"\x00\x00" * 320]

    async def stream_pcm(self, text):
        self.requests.append(text)
        for chunk in self.chunks:
            await asyncio.sleep(0)
            yield chunk


class FakeUrlResponse:
    def __init__(self, chunks):
        self.chunks = list(chunks)
        self.status = 200

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        return False

    def read(self, n=-1):
        if not self.chunks:
            return b""
        return self.chunks.pop(0)


class ElevenLabsBridgeTests(unittest.IsolatedAsyncioTestCase):
    def make_bridge(self, *, store=None, ws=None, tts=None):
        bridge = bridge_mod.TextRealtimeElevenLabsBridge(
            call_id="11111111-1111-4111-8111-111111111111",
            session={"language": "ru", "task": "Технический dry-run."},
            audio_type=0x10,
            payload_len=320,
            writer=None,
            openai_api_key="test-openai-key",
            realtime_model="gpt-realtime",
            tts_client=tts or FakeTtsClient(),
            store=store or DummyStore(),
        )
        if ws is not None:
            bridge.ws = ws
        return bridge

    async def test_connect_uses_realtime_text_shape_without_openai_audio_voice(self):
        fake_ws = FakeWebSocket()
        captured = {}
        original_connect = bridge_mod.websockets.connect

        async def fake_connect(url, *, additional_headers, **kwargs):
            captured["url"] = url
            captured["headers"] = additional_headers
            captured["kwargs"] = kwargs
            return fake_ws

        bridge_mod.websockets.connect = fake_connect
        try:
            bridge = self.make_bridge(store=DummyStore())
            await bridge.connect()
        finally:
            bridge_mod.websockets.connect = original_connect

        self.assertEqual(captured["url"], "wss://api.openai.com/v1/realtime?model=gpt-realtime")
        self.assertIn("Authorization", captured["headers"])
        self.assertNotIn("OpenAI-Beta", captured["headers"])

        session_update = fake_ws.sent[0]
        self.assertEqual(session_update["type"], "session.update")
        session = session_update["session"]
        self.assertEqual(session["type"], "realtime")
        self.assertEqual(session["output_modalities"], ["text"])
        self.assertEqual(session["audio"]["input"]["format"], {"type": "audio/pcm", "rate": 24000})
        self.assertNotIn("output", session["audio"], "OpenAI must not synthesize audio in the ElevenLabs bridge")

        response_create = fake_ws.sent[1]
        self.assertEqual(response_create["type"], "response.create")
        self.assertEqual(response_create["response"]["output_modalities"], ["text"])
        self.assertIn("Технический dry-run", response_create["response"]["instructions"])

    async def test_realtime_text_done_triggers_elevenlabs_tts_and_transcript(self):
        fake_ws = FakeWebSocket(
            [
                {"type": "conversation.item.input_audio_transcription.completed", "transcript": "Здравствуйте"},
                {"type": "response.output_text.delta", "delta": "Привет, "},
                {"type": "response.output_text.delta", "delta": "аудиомост работает."},
                {"type": "response.output_text.done"},
                {"type": "response.done"},
            ]
        )
        tts = FakeTtsClient(chunks=[b"\x01\x00" * 640])
        store = DummyStore()
        bridge = self.make_bridge(store=store, ws=fake_ws, tts=tts)

        await bridge.receive_realtime()
        if bridge.current_tts_task:
            await bridge.current_tts_task

        self.assertEqual(tts.requests, ["Привет, аудиомост работает."])
        payload = bridge.out_q.get_nowait()
        self.assertGreater(len(payload), 0)
        speakers = [(item["speaker"], item["text"]) for item in bridge.transcript]
        self.assertIn(("callee", "Здравствуйте"), speakers)
        self.assertIn(("assistant", "Привет, аудиомост работает."), speakers)
        self.assertTrue(any("transcript" in patch for patch in store.patches))

    async def test_barge_in_during_elevenlabs_tts_does_not_cancel_inactive_realtime_response(self):
        fake_ws = FakeWebSocket([{"type": "input_audio_buffer.speech_started"}])
        bridge = self.make_bridge(ws=fake_ws)
        bridge.out_q.put_nowait(b"queued-audio")

        async def never_finishes():
            await asyncio.Future()

        bridge.current_tts_task = asyncio.create_task(never_finishes())
        await bridge.receive_realtime()
        await asyncio.sleep(0)

        self.assertTrue(bridge.current_tts_task.cancelled())
        self.assertTrue(bridge.out_q.empty())
        self.assertEqual(fake_ws.sent, [])

    async def test_response_cancel_not_active_error_is_ignored_as_benign_race(self):
        fake_ws = FakeWebSocket(
            [
                {
                    "type": "error",
                    "error": {
                        "type": "invalid_request_error",
                        "code": "response_cancel_not_active",
                        "message": "Cancellation failed: no active response found",
                    },
                }
            ]
        )
        store = DummyStore()
        bridge = self.make_bridge(store=store, ws=fake_ws)

        await bridge.receive_realtime()

        self.assertFalse(bridge.failure_seen)
        self.assertFalse(any(patch.get("status") == "failed" for patch in store.patches))

    async def test_handle_client_starts_text_realtime_after_uuid_before_callee_speaks(self):
        call_id = "55555555-5555-4555-8555-555555555555"
        session_dir = pathlib.Path(tempfile.mkdtemp(prefix="novofon-elevenlabs-session-"))
        (session_dir / f"{call_id}.json").write_text(
            json.dumps({"callId": call_id, "task": "Поздоровайся первым.", "status": "dialing"}),
            encoding="utf-8",
        )
        connected = asyncio.Event()

        class FakeBridge:
            def __init__(self, **kwargs):
                self.call_id = kwargs["call_id"]

            async def connect(self):
                connected.set()

            async def receive_realtime(self):
                await asyncio.Future()

            async def write_to_asterisk(self):
                await asyncio.Future()

            async def send_audio_from_asterisk(self, payload):
                pass

            async def close(self, status="completed", error=None):
                pass

        class FakeClient:
            def __init__(self, **kwargs):
                self.output_rate = 16000

        original_bridge = bridge_mod.TextRealtimeElevenLabsBridge
        original_client = bridge_mod.ElevenLabsTtsClient
        bridge_mod.TextRealtimeElevenLabsBridge = FakeBridge
        bridge_mod.ElevenLabsTtsClient = FakeClient
        args = types.SimpleNamespace(
            session_dir=str(session_dir),
            session_wait=0.1,
            openai_api_key="test-openai-key",
            elevenlabs_api_key="test-key",
            realtime_model="gpt-realtime",
            elevenlabs_model="eleven_flash_v2_5",
            elevenlabs_voice_id="voice-test",
            elevenlabs_output_format="pcm_16000",
            elevenlabs_language_code="ru",
        )

        async def serve(reader, writer):
            await bridge_mod.handle_client(reader, writer, args)

        server = await asyncio.start_server(serve, "127.0.0.1", 0)
        try:
            host, port = server.sockets[0].getsockname()[:2]
            reader, writer = await asyncio.open_connection(host, port)
            writer.write(bridge_mod.packet(bridge_mod.TYPE_UUID, uuid.UUID(call_id).bytes))
            await writer.drain()
            try:
                await asyncio.wait_for(connected.wait(), timeout=0.2)
            finally:
                writer.write(bridge_mod.packet(bridge_mod.TYPE_TERMINATE))
                await writer.drain()
                writer.close()
                await writer.wait_closed()
        finally:
            bridge_mod.TextRealtimeElevenLabsBridge = original_bridge
            bridge_mod.ElevenLabsTtsClient = original_client
            server.close()
            await server.wait_closed()

    async def test_elevenlabs_client_stream_uses_expected_endpoint_payload_and_headers(self):
        captured = {}
        original_urlopen = bridge_mod.urllib.request.urlopen

        def fake_urlopen(request, timeout):
            captured["url"] = request.full_url
            captured["timeout"] = timeout
            captured["headers"] = dict(request.header_items())
            captured["body"] = json.loads(request.data.decode("utf-8"))
            return FakeUrlResponse([b"abc", b"def"])

        bridge_mod.urllib.request.urlopen = fake_urlopen
        try:
            client = bridge_mod.ElevenLabsTtsClient(
                api_key="test-key",
                voice_id="voice/test",
                model_id="eleven_flash_v2_5",
                output_format="pcm_16000",
                language_code="ru",
                timeout=12,
            )
            chunks = []
            async for chunk in client.stream_pcm("Привет"):
                chunks.append(chunk)
        finally:
            bridge_mod.urllib.request.urlopen = original_urlopen

        self.assertEqual(chunks, [b"abc", b"def"])
        self.assertIn("/v1/text-to-speech/voice%2Ftest/stream", captured["url"])
        self.assertIn("output_format=pcm_16000", captured["url"])
        self.assertEqual(captured["headers"].get("Xi-api-key"), "test-key")
        self.assertEqual(captured["body"]["model_id"], "eleven_flash_v2_5")
        self.assertEqual(captured["body"]["language_code"], "ru")
        self.assertEqual(captured["body"]["text"], "Привет")
        self.assertEqual(captured["timeout"], 12)


if __name__ == "__main__":
    unittest.main()
