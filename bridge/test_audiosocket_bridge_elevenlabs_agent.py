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

from websockets.exceptions import ConnectionClosedOK

BRIDGE_PATH = pathlib.Path(__file__).with_name("audiosocket_bridge_elevenlabs_agent.py")
spec = importlib.util.spec_from_file_location("audiosocket_bridge_elevenlabs_agent", BRIDGE_PATH)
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


class FakeUrlResponse:
    def __init__(self, body):
        self.body = json.dumps(body).encode("utf-8")
        self.status = 200

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        return False

    def read(self):
        return self.body


class ElevenLabsAgentBridgeTests(unittest.IsolatedAsyncioTestCase):
    def make_bridge(self, *, store=None, ws=None, signed_url: str | None = "wss://example.invalid/convai"):
        bridge = bridge_mod.ElevenLabsAgentBridge(
            call_id="11111111-1111-4111-8111-111111111111",
            session={"language": "ru", "task": "Технический dry-run."},
            audio_type=0x10,
            payload_len=320,
            writer=None,
            agent_id="agent_test",
            api_key="test-key",
            signed_url=signed_url,
            public_agent=False,
            agent_llm="qwen36-35b-a3b",
            voice_id="voice-test",
            language="ru",
            input_format="pcm_16000",
            output_format="pcm_16000",
            store=store or DummyStore(),
        )
        if ws is not None:
            bridge.ws = ws
        return bridge

    async def test_connect_sends_conversation_initiation_override(self):
        fake_ws = FakeWebSocket()
        captured = {}
        original_connect = bridge_mod.websockets.connect
        override_env = {
            "ELEVENLABS_AGENT_TEMPERATURE": "0.8",
            "ELEVENLABS_TTS_STABILITY": "0.35",
            "ELEVENLABS_TTS_SIMILARITY_BOOST": "0.9",
            "ELEVENLABS_TTS_SPEED": "1.05",
        }
        old_env = {key: os.environ.get(key) for key in override_env}

        async def fake_connect(url, **kwargs):
            captured["url"] = url
            captured["kwargs"] = kwargs
            return fake_ws

        bridge_mod.websockets.connect = fake_connect
        try:
            os.environ.update(override_env)
            bridge = self.make_bridge(store=DummyStore(), signed_url="wss://signed.example/agent")
            await bridge.connect()
        finally:
            bridge_mod.websockets.connect = original_connect
            for key, value in old_env.items():
                if value is None:
                    os.environ.pop(key, None)
                else:
                    os.environ[key] = value

        self.assertEqual(captured["url"], "wss://signed.example/agent")
        init = fake_ws.sent[0]
        self.assertEqual(init["type"], "conversation_initiation_client_data")
        override = init["conversation_config_override"]
        self.assertEqual(override["agent"]["prompt"]["llm"], "qwen36-35b-a3b")
        self.assertEqual(override["agent"]["language"], "ru")
        self.assertEqual(override["agent"]["prompt"]["temperature"], 0.8)
        self.assertNotIn("prompt", override["agent"]["prompt"])
        self.assertEqual(override["tts"]["voice_id"], "voice-test")
        self.assertEqual(override["tts"]["stability"], 0.35)
        self.assertEqual(override["tts"]["similarity_boost"], 0.9)
        self.assertEqual(override["tts"]["speed"], 1.05)
        self.assertNotIn("conversation", override)
        self.assertEqual(init["dynamic_variables"]["call_id"], "11111111-1111-4111-8111-111111111111")
        self.assertEqual(fake_ws.sent[1]["type"], "contextual_update")
        self.assertIn("Технический dry-run", fake_ws.sent[1]["text"])

    async def test_agent_ui_first_mode_omits_tuning_overrides_and_sends_task_as_context(self):
        bridge = bridge_mod.ElevenLabsAgentBridge(
            call_id="11111111-1111-4111-8111-111111111111",
            session={"language": "ru", "task": "Уточни, можно ли заказать торт Рыжик к субботе."},
            audio_type=0x10,
            payload_len=320,
            writer=None,
            agent_id="agent_test",
            api_key="test-key",
            signed_url="wss://example.invalid/convai",
            public_agent=False,
            agent_llm=None,
            voice_id=None,
            language=None,
            input_format="pcm_16000",
            output_format="pcm_16000",
            store=DummyStore(),
        )

        init = bridge.initiation_payload()

        self.assertNotIn("conversation_config_override", init)
        self.assertEqual(init["dynamic_variables"]["call_id"], "11111111-1111-4111-8111-111111111111")
        self.assertEqual(init["dynamic_variables"]["call_task"], "Уточни, можно ли заказать торт Рыжик к субботе.")
        context = bridge.contextual_update_payload()
        self.assertEqual(context["type"], "contextual_update")
        self.assertIn("Уточни, можно ли заказать торт Рыжик", context["text"])

    async def test_omits_default_first_message_when_session_does_not_explicitly_set_one(self):
        bridge = self.make_bridge(store=DummyStore())

        init = bridge.initiation_payload()
        override = init["conversation_config_override"]

        self.assertNotIn("first_message", override["agent"])
        self.assertNotIn("Здравствуйте. Сейчас уточню информацию", json.dumps(init, ensure_ascii=False))

    async def test_sends_explicit_session_first_message_when_provided(self):
        bridge = self.make_bridge(store=DummyStore())
        bridge.session["firstMessage"] = "Здравствуйте. Хотел узнать — можно ли заказать торт Рыжик к субботе?"

        init = bridge.initiation_payload()
        override = init["conversation_config_override"]

        self.assertEqual(
            override["agent"]["first_message"],
            "Здравствуйте. Хотел узнать — можно ли заказать торт Рыжик к субботе?",
        )

    async def test_derives_scenario_first_message_from_greeting_instruction(self):
        bridge = self.make_bridge(store=DummyStore())
        bridge.session["task"] = (
            "Сценарий звонка в кулинарию.\n\n"
            "Правила разговора:\n"
            "— Здоровайся просто: «Здравствуйте. Хотел узнать — можно ли у вас заказать торт „Рыжик\" к субботе?»\n"
            "— Говори коротко."
        )

        init = bridge.initiation_payload()
        override = init["conversation_config_override"]

        self.assertEqual(
            override["agent"]["first_message"],
            "Здравствуйте. Хотел узнать — можно ли у вас заказать торт „Рыжик\" к субботе?",
        )

    async def test_derives_first_message_from_inbound_represent_yourself_instruction(self):
        bridge = self.make_bridge(store=DummyStore())
        bridge.session["task"] = (
            "На входящих представляйся: «Здравствуйте, я личный ассистент Виталия. Чем могу помочь?». "
            "Узнавай имя и цель звонка."
        )

        init = bridge.initiation_payload()

        self.assertEqual(
            init["conversation_config_override"]["agent"]["first_message"],
            "Здравствуйте, я личный ассистент Виталия. Чем могу помочь?",
        )

    async def test_derives_first_message_from_labeled_inbound_greeting(self):
        bridge = self.make_bridge(store=DummyStore())
        bridge.session["task"] = (
            "1. Приветствие (используй как есть): «Здравствуйте, я личный ассистент Виталия. Чем могу помочь?»"
        )

        init = bridge.initiation_payload()

        self.assertEqual(
            init["conversation_config_override"]["agent"]["first_message"],
            "Здравствуйте, я личный ассистент Виталия. Чем могу помочь?",
        )

    async def test_auto_language_omits_runtime_language_override_for_multilingual_asr(self):
        bridge = self.make_bridge(store=DummyStore())
        bridge.language = "auto"

        init = bridge.initiation_payload()
        override = init["conversation_config_override"]

        self.assertNotIn("language", override["agent"])
        self.assertEqual(init["dynamic_variables"]["language"], "auto")

    async def test_resolves_private_agent_signed_url_with_api_key(self):
        captured = {}
        original_urlopen = bridge_mod.urllib.request.urlopen

        def fake_urlopen(request, timeout):
            captured["url"] = request.full_url
            captured["headers"] = dict(request.header_items())
            captured["timeout"] = timeout
            return FakeUrlResponse({"signed_url": "wss://signed.example/private-agent"})

        bridge_mod.urllib.request.urlopen = fake_urlopen
        try:
            bridge = self.make_bridge(signed_url=None)
            url = await bridge._resolve_ws_url()
        finally:
            bridge_mod.urllib.request.urlopen = original_urlopen

        self.assertEqual(url, "wss://signed.example/private-agent")
        self.assertIn("agent_id=agent_test", captured["url"])
        self.assertEqual(captured["headers"].get("Xi-api-key"), "test-key")
        self.assertEqual(captured["timeout"], 20)

    async def test_public_agent_url_does_not_need_api_key(self):
        bridge = self.make_bridge(signed_url=None)
        bridge.public_agent = True
        bridge.api_key = None
        url = await bridge._resolve_ws_url()
        self.assertIn("wss://api.elevenlabs.io/v1/convai/conversation", url)
        self.assertIn("agent_id=agent_test", url)

    async def test_receive_agent_handles_metadata_audio_ping_transcript_and_tools(self):
        pcm16 = b"\x01\x00" * 320
        fake_ws = FakeWebSocket(
            [
                {
                    "type": "conversation_initiation_metadata",
                    "conversation_initiation_metadata_event": {
                        "conversation_id": "conv_test",
                        "user_input_audio_format": "pcm_16000",
                        "agent_output_audio_format": "pcm_16000",
                    },
                },
                {"type": "ping", "ping_event": {"event_id": 7, "ping_ms": 0}},
                {"type": "user_transcript", "user_transcription_event": {"user_transcript": "Здравствуйте"}},
                {"type": "agent_response", "agent_response_event": {"agent_response": "Привет, агент работает."}},
                {"type": "audio", "audio_event": {"audio_base_64": base64.b64encode(pcm16).decode("ascii"), "event_id": 8}},
                {"type": "client_tool_call", "client_tool_call": {"tool_name": "x", "tool_call_id": "tool1", "parameters": {}, "event_id": 9, "expects_response": True}},
                {"type": "agent_response_complete", "agent_response_complete_event": {"event_id": 10}},
            ]
        )
        store = DummyStore()
        bridge = self.make_bridge(store=store, ws=fake_ws)

        await bridge.receive_agent()

        self.assertEqual(bridge.conversation_id, "conv_test")
        self.assertEqual(fake_ws.sent[0], {"type": "pong", "event_id": 7})
        self.assertEqual(fake_ws.sent[1]["type"], "client_tool_result")
        self.assertTrue(fake_ws.sent[1]["is_error"])
        payload = bridge.out_q.get_nowait()
        self.assertGreater(len(payload), 0)
        speakers = [(item["speaker"], item["text"]) for item in bridge.transcript]
        self.assertIn(("callee", "Здравствуйте"), speakers)
        self.assertIn(("assistant", "Привет, агент работает."), speakers)
        self.assertTrue(any(patch.get("elevenlabsConversationId") == "conv_test" for patch in store.patches))
        self.assertTrue(any("transcript" in patch for patch in store.patches))

    async def test_send_audio_from_asterisk_resamples_to_agent_input_format(self):
        fake_ws = FakeWebSocket()
        bridge = self.make_bridge(ws=fake_ws)
        bridge.asterisk_rate = 8000
        bridge.input_format = "pcm_16000"

        await bridge.send_audio_from_asterisk(b"\x00\x00" * 160)

        sent = fake_ws.sent[0]
        self.assertIn("user_audio_chunk", sent)
        decoded = base64.b64decode(sent["user_audio_chunk"])
        # 160 samples at 8 kHz -> ~320 samples at 16 kHz -> 640 bytes.
        self.assertGreaterEqual(len(decoded), 600)

    async def test_send_audio_from_asterisk_treats_normal_agent_close_as_completed(self):
        class NormallyClosedWebSocket(FakeWebSocket):
            async def send(self, raw):
                raise ConnectionClosedOK(None, None)

        store = DummyStore()
        bridge = self.make_bridge(store=store, ws=NormallyClosedWebSocket())
        bridge.asterisk_rate = 8000
        bridge.input_format = "pcm_16000"

        await bridge.send_audio_from_asterisk(b"\x00\x00" * 160)

        self.assertTrue(bridge.closed)
        self.assertFalse(bridge.failure_seen)
        self.assertFalse(any(patch.get("status") == "failed" for patch in store.patches))

    async def test_close_posts_completion_event_when_bridge_events_url_is_configured(self):
        captured = {}
        original_urlopen = bridge_mod.urllib.request.urlopen

        class FakePostResponse:
            status = 200

            def __enter__(self):
                return self

            def __exit__(self, exc_type, exc, tb):
                return False

            def read(self):
                return b'{"ok":true}'

        def fake_urlopen(request, timeout):
            captured["url"] = request.full_url
            captured["headers"] = dict(request.header_items())
            captured["timeout"] = timeout
            captured["body"] = json.loads(request.data.decode("utf-8"))
            return FakePostResponse()

        bridge_mod.urllib.request.urlopen = fake_urlopen
        try:
            store = DummyStore()
            bridge = self.make_bridge(store=store)
            bridge.bridge_events_url = "http://127.0.0.1:18776/voice/bridge-events"
            bridge.transcript.append({"speaker": "callee", "text": "Подтверждаем бронь", "at": "2026-07-13T08:30:00Z"})
            await bridge.close(status="completed")
        finally:
            bridge_mod.urllib.request.urlopen = original_urlopen

        self.assertEqual(captured["url"], "http://127.0.0.1:18776/voice/bridge-events")
        self.assertEqual(captured["timeout"], 3)
        self.assertEqual(captured["headers"].get("Content-type") or captured["headers"].get("Content-Type"), "application/json")
        self.assertEqual(captured["body"]["type"], "call.completed")
        self.assertEqual(captured["body"]["callId"], "11111111-1111-4111-8111-111111111111")
        self.assertEqual(captured["body"]["status"], "completed")
        self.assertEqual(captured["body"]["result"]["success"], True)
        self.assertEqual(captured["body"]["transcript"][0]["text"], "Подтверждаем бронь")

    async def test_handle_client_starts_agent_after_uuid_before_callee_speaks(self):
        call_id = "55555555-5555-4555-8555-555555555555"
        session_dir = pathlib.Path(tempfile.mkdtemp(prefix="novofon-elevenlabs-agent-session-"))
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

            async def receive_agent(self):
                await asyncio.Future()

            async def write_to_asterisk(self):
                await asyncio.Future()

            async def send_audio_from_asterisk(self, payload):
                pass

            async def close(self, status="completed", error=None):
                pass

        original_bridge = bridge_mod.ElevenLabsAgentBridge
        bridge_mod.ElevenLabsAgentBridge = FakeBridge
        args = types.SimpleNamespace(
            session_dir=str(session_dir),
            session_wait=0.1,
            agent_id="agent_test",
            elevenlabs_api_key="test-key",
            signed_url="wss://signed.example/agent",
            public_agent=False,
            agent_llm="qwen36-35b-a3b",
            voice_id="voice-test",
            language="ru",
            input_format="pcm_16000",
            output_format="pcm_16000",
            bridge_events_url="",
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
            bridge_mod.ElevenLabsAgentBridge = original_bridge
            server.close()
            await server.wait_closed()


if __name__ == "__main__":
    unittest.main()
