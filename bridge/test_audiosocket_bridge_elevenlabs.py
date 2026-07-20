import asyncio
import base64
import importlib.util
import json
import os
import pathlib
import tempfile
import types
import unittest
import uuid
from unittest.mock import AsyncMock, patch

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


class FakeGenVoiceClient:
    def __init__(self):
        self.model_id = "genvoice-realtime"
        self.voice_id = "voice-gen"
        self.output_rate = 8000
        self.connected = False
        self.generation_active = False
        self.text_deltas = []
        self.finished = False
        self.interrupted = False
        self.audio_ready = asyncio.Event()
        self.done = asyncio.Event()

    async def connect(self):
        self.connected = True

    async def start_utterance(self):
        self.generation_active = True

    async def send_text_delta(self, text, *, flush=False):
        self.text_deltas.append((text, flush))
        self.audio_ready.set()

    async def finish_utterance(self):
        self.finished = True
        self.generation_active = False
        self.done.set()

    async def audio_chunks(self):
        await self.audio_ready.wait()
        yield b"\x01\x00" * 320
        await self.done.wait()

    async def interrupt(self):
        self.interrupted = True
        self.generation_active = False
        self.done.set()

    async def close(self):
        self.connected = False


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

    async def test_inbound_guarded_exposes_consult_tool_and_uses_exact_first_message(self):
        fake_ws = FakeWebSocket()
        captured = {}
        original_connect = bridge_mod.websockets.connect

        async def fake_connect(url, *, additional_headers, **kwargs):
            captured["url"] = url
            return fake_ws

        bridge_mod.websockets.connect = fake_connect
        try:
            bridge = bridge_mod.TextRealtimeElevenLabsBridge(
                call_id="11111111-1111-4111-8111-111111111111",
                session={
                    "direction": "inbound",
                    "consult": {"mode": "guarded"},
                    "firstMessage": "Здравствуйте, я личный ассистент Виталия. Чем могу помочь?",
                    "task": "Прими входящий звонок и выясни цель обращения.",
                    "language": "ru",
                },
                audio_type=0x10,
                payload_len=320,
                writer=None,
                openai_api_key="test-openai-key",
                realtime_model="gpt-realtime",
                tts_client=FakeTtsClient(),
                store=DummyStore(),
                consult_url="http://127.0.0.1:18776/voice/consult",
            )
            await bridge.connect()
        finally:
            bridge_mod.websockets.connect = original_connect

        session_update = fake_ws.sent[0]["session"]
        self.assertEqual([tool["name"] for tool in session_update["tools"]], ["consult_openclaw"])
        self.assertEqual(session_update["tool_choice"], "auto")
        first_response = fake_ws.sent[1]["response"]["instructions"]
        self.assertIn("Здравствуйте, я личный ассистент Виталия. Чем могу помочь?", first_response)
        self.assertNotIn("голосовой агент", first_response.lower())

    async def test_openai_guarded_consult_posts_once_returns_output_and_resumes(self):
        store = DummyStore()
        bridge = bridge_mod.TextRealtimeElevenLabsBridge(
            call_id="11111111-1111-4111-8111-111111111111",
            session={"direction": "inbound", "consult": {"mode": "guarded"}},
            audio_type=0x10,
            payload_len=320,
            writer=None,
            openai_api_key="test-openai-key",
            realtime_model="gpt-realtime",
            tts_client=FakeTtsClient(),
            store=store,
            consult_url="http://127.0.0.1:18776/voice/consult",
        )
        bridge.ws = FakeWebSocket()

        with patch.object(
            bridge_mod,
            "_post_consult_request",
            AsyncMock(return_value={"ok": True, "answer": "Передайте, что Виталий перезвонит вечером."}),
        ) as post_mock:
            await bridge._handle_consult_function_call(
                {
                    "type": "response.function_call_arguments.done",
                    "name": "consult_openclaw",
                    "call_id": "call-consult-1",
                    "arguments": json.dumps({"question": "Когда Виталий сможет перезвонить?"}, ensure_ascii=False),
                }
            )
            await bridge._handle_consult_function_call(
                {
                    "type": "response.function_call_arguments.done",
                    "name": "consult_openclaw",
                    "call_id": "call-consult-2",
                    "arguments": json.dumps({"question": "Повторный вопрос"}, ensure_ascii=False),
                }
            )

        self.assertEqual(post_mock.await_count, 1)
        sent = bridge.ws.sent
        output = next(event for event in sent if event.get("type") == "conversation.item.create")
        self.assertEqual(output["item"]["type"], "function_call_output")
        self.assertEqual(output["item"]["call_id"], "call-consult-1")
        self.assertIn("перезвонит вечером", output["item"]["output"])
        self.assertTrue(any(event.get("type") == "response.create" for event in sent))
        self.assertTrue(any(item.get("consultAudit", {}).get("status") == "success" for item in store.patches))

    async def test_genvoice_bridge_streams_openai_text_deltas_before_response_done(self):
        tts = FakeGenVoiceClient()
        bridge = bridge_mod.TextRealtimeGenVoiceBridge(
            call_id="11111111-1111-4111-8111-111111111111",
            session={"task": "Поздоровайся.", "language": "ru"},
            audio_type=0x10,
            payload_len=320,
            writer=None,
            openai_api_key="test-openai-key",
            realtime_model="gpt-realtime",
            tts_client=tts,
            store=DummyStore(),
        )
        bridge.ws = FakeWebSocket(
            [
                {"type": "response.created"},
                {"type": "response.output_text.delta", "delta": "Здравствуйте, "},
                {"type": "response.output_text.delta", "delta": "чем могу помочь?"},
                {"type": "response.output_text.done", "text": "Здравствуйте, чем могу помочь?"},
                {"type": "response.done"},
            ]
        )

        await tts.connect()
        await bridge.receive_realtime()
        await asyncio.wait_for(bridge.genvoice_audio_task, timeout=1.0)

        self.assertEqual([item[0] for item in tts.text_deltas], ["Здравствуйте, ", "чем могу помочь?"])
        self.assertTrue(tts.finished)
        first_chunk = await bridge.out_q.get()
        second_chunk = await bridge.out_q.get()
        self.assertEqual(first_chunk + second_chunk, b"\x01\x00" * 320)
        self.assertEqual(bridge.transcript[-1]["text"], "Здравствуйте, чем могу помочь?")

    async def test_genvoice_barge_in_interrupts_audio_without_canceling_inactive_openai_response(self):
        tts = FakeGenVoiceClient()
        bridge = bridge_mod.TextRealtimeGenVoiceBridge(
            call_id="11111111-1111-4111-8111-111111111111",
            session={"task": "Проверка.", "language": "ru"},
            audio_type=0x10,
            payload_len=320,
            writer=None,
            openai_api_key="test-openai-key",
            realtime_model="gpt-realtime",
            tts_client=tts,
            store=DummyStore(),
        )
        bridge.ws = FakeWebSocket([])
        bridge.realtime_response_active = False
        bridge._genvoice_utterance_started = True
        tts.generation_active = True
        await bridge.out_q.put(b"queued-audio")

        await bridge._barge_in()

        self.assertTrue(tts.interrupted)
        self.assertTrue(bridge.out_q.empty())
        sent = [json.loads(item) for item in bridge.ws.sent]
        self.assertNotIn("response.cancel", [item.get("type") for item in sent])

    async def test_missing_session_can_be_created_only_from_active_phone_duty(self):
        duty = {
            "active": True,
            "dutyId": "duty-1",
            "ownerName": "Виталий",
            "briefing": "Узнать цель звонка, без обещаний от имени владельца.",
            "caller": "test-caller",
        }

        with tempfile.TemporaryDirectory() as tmp, patch.object(
            bridge_mod, "fetch_active_phone_duty", AsyncMock(return_value=duty)
        ):
            session = await bridge_mod.handle_inbound_call(
                call_id="11111111-1111-4111-8111-111111111111",
                control_url="http://127.0.0.1:18776/voice/phone-duty",
                session_dir=pathlib.Path(tmp),
                timeout=2.0,
            )
            saved = json.loads((pathlib.Path(tmp) / "11111111-1111-4111-8111-111111111111.json").read_text())

        self.assertEqual(session["direction"], "inbound")
        self.assertEqual(session["consult"]["mode"], "guarded")
        self.assertIn("личный ассистент", session["firstMessage"].lower())
        self.assertNotIn("голосовой", session["firstMessage"].lower())
        self.assertEqual(saved["callId"], session["callId"])

    async def test_close_posts_authenticated_bridge_completion_event(self):
        store = DummyStore()
        bridge = bridge_mod.TextRealtimeElevenLabsBridge(
            call_id="11111111-1111-4111-8111-111111111111",
            session={},
            audio_type=0x10,
            payload_len=320,
            writer=None,
            openai_api_key="test-openai-key",
            realtime_model="gpt-realtime",
            tts_client=FakeTtsClient(),
            store=store,
            bridge_events_url="http://127.0.0.1:18776/voice/bridge-events",
        )
        bridge._post_bridge_event = AsyncMock()
        await bridge.close(status="completed")
        bridge._post_bridge_event.assert_awaited_once()
        self.assertIsNotNone(bridge._post_bridge_event.await_args)
        payload = bridge._post_bridge_event.await_args.args[0]
        self.assertEqual(payload["type"], "call.completed")
        self.assertEqual(payload["callId"], bridge.call_id)

    async def test_bridge_completion_timeout_covers_direct_telegram_delivery_latency(self):
        captured = {}
        original_urlopen = bridge_mod.urllib.request.urlopen

        def fake_urlopen(request, timeout):
            captured["url"] = request.full_url
            captured["timeout"] = timeout
            return FakeUrlResponse([b"{}"])

        bridge_mod.urllib.request.urlopen = fake_urlopen
        try:
            bridge = self.make_bridge(store=DummyStore())
            bridge.bridge_events_url = "http://127.0.0.1:18776/voice/bridge-events"
            await bridge._post_bridge_event({"type": "call.completed", "callId": bridge.call_id})
        finally:
            bridge_mod.urllib.request.urlopen = original_urlopen

        self.assertEqual(captured["url"], "http://127.0.0.1:18776/voice/bridge-events")
        self.assertEqual(captured["timeout"], 15.0)


if __name__ == "__main__":
    unittest.main()
